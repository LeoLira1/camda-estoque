import streamlit as st
import pandas as pd
import libsql
import re
import os
import time
import threading
import logging
import random
import base64
import hmac
import io
import unicodedata
import html as _esc_html
import calendar as _cal_mod
from difflib import get_close_matches as _gcm
import plotly.graph_objects as go
from datetime import datetime, timedelta, date, timezone
from PIL import Image
from db_mapa import (
    ensure_mapa_tables,
    get_paletes_rack,
    get_todos_paletes,
    get_produtos_mapa,
    buscar_produto_todas_ruas,
    get_ocupacao_geral,
    upsert_palete,
    delete_palete,
    mover_palete,
    add_produto_mapa,
    delete_produto_mapa,
    sync_quantidades_from_estoque,
    get_posicoes_vazias,
)
from mapa_3d_component import render_rack_3d
from mural_tab import mural_tab as _render_mural_tab
from inventario_ciclico_tab import (
    build_inventario_ciclico_tab as _render_ciclico_tab,
    _upsert_inventario_cicli as _cicli_upsert,
)
from historico_contagem_tab import build_historico_contagem_tab as _render_historico_contagem_tab
from etiquetas_tab import build_etiquetas_tab as _render_etiquetas_tab
import lotes_historico
from theme import ROOT_VARS as _THEME_ROOT_VARS

# ── Page Config ──────────────────────────────────────────────────────────────
st.set_page_config(
    page_title="CAMDA Estoque Mestre",
    page_icon="🌿",
    layout="wide",
    initial_sidebar_state="collapsed",
)

# Fuso horário de Brasília (UTC-3) — usado em todo o sistema
_BRT = timezone(timedelta(hours=-3))


# ── Segredos e senhas ────────────────────────────────────────────────────────
# Definido aqui no topo (e não junto da conexão com o banco) porque a tela de
# login roda logo abaixo e precisa das senhas.
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass


def _get_secret(key: str) -> str:
    try:
        return st.secrets[key]
    except (KeyError, FileNotFoundError, AttributeError):
        return os.environ.get(key, "")


# Senhas configuradas fora do código: Secrets do Streamlit Cloud, arquivo
# .streamlit/secrets.toml (local, não versionado) ou variável de ambiente.
#   CAMDA_ACCESS_PASSWORD → entrar no dashboard
#   CAMDA_EDIT_PASSWORD   → liberar upload, ajuste e exclusão de estoque
ACCESS_PASSWORD = _get_secret("CAMDA_ACCESS_PASSWORD")
EDIT_PASSWORD   = _get_secret("CAMDA_EDIT_PASSWORD")


def _senha_confere(digitada: str, esperada: str) -> bool:
    """Compara em tempo constante. Senha não configurada nunca confere.

    A comparação é feita em bytes: hmac.compare_digest() com str levanta
    TypeError se houver caractere não-ASCII, e senha com acento é comum aqui.
    """
    if not esperada:
        return False
    return hmac.compare_digest(
        str(digitada).encode("utf-8"), str(esperada).encode("utf-8")
    )


# ── Escape de texto vindo do usuário/banco em blocos HTML ─────────────────────
# O sanitizador de markdown do Streamlit remove on*/<script>/javascript:, mas
# NÃO bloqueia <iframe srcdoc="...">, que executa JS arbitrário na origem do
# app (roubo de cookie/token XSRF). Todo campo de texto livre que o usuário
# digita (observação, motivo, nome de produto, cooperado) e que é interpolado
# em f-string com unsafe_allow_html PRECISA passar por aqui. Sem isto, é XSS
# armazenado. Só use texto cru em HTML quando ele for gerado pelo próprio código.
def _hx(v) -> str:
    """HTML-escape defensivo para interpolar texto do usuário em st.markdown."""
    if v is None:
        return ""
    return _esc_html.escape(str(v), quote=True)


def _avisar_erro_banco(onde: str, e: Exception) -> None:
    """Mostra na tela (sem derrubar a página) que uma leitura do banco falhou.

    Antes, esses erros caíam num ``except`` que devolvia lista vazia: a aba
    mostrava "nada encontrado" e ninguém sabia que a consulta tinha quebrado
    (foi assim com a coluna ``motivo`` de lancamentos_manuais). Também vai para o
    log. Fora de uma execução do Streamlit (thread, teste) o st.warning é ignorado.
    """
    logging.getLogger("camda").warning("erro de banco em %s: %s", onde, e)
    if _is_turso_blocked(e):
        try:
            st.warning(f"⚠️ **{onde}**: {_MSG_TURSO_BLOQUEADO}")
        except Exception:
            pass
        return
    try:
        st.warning(f"⚠️ Não consegui ler **{onde}** do banco — a lista abaixo pode estar incompleta. Erro: `{e}`")
    except Exception:
        pass


# ── Turso bloqueado (cota mensal estourada) ──────────────────────────────────
# Quando a cota de "row reads" do plano acaba, o Turso responde BLOCKED a tudo
# que chega nele: sync da réplica e qualquer escrita. A réplica local continua
# respondendo leituras, então o app segue mostrando o último retrato sincronizado
# em vez de quebrar com traceback.
class TursoBloqueado(RuntimeError):
    """O Turso recusou a operação por cota/bloqueio e não há réplica local."""


_BLOCKED_PISTAS = (
    "blocked", "quota", "upgrade your plan", "payment required",
    "operations are forbidden", "reads are forbidden", "writes are forbidden",
)


def _is_turso_blocked(e) -> bool:
    """True se a exceção é o bloqueio por cota do Turso (erro BLOCKED)."""
    txt = str(e).lower()
    return any(p in txt for p in _BLOCKED_PISTAS)


_MSG_TURSO_BLOQUEADO = (
    "O banco de dados (Turso) **bloqueou o acesso porque a cota mensal de leituras "
    "do plano acabou**. Nada foi perdido. As gravações voltam sozinhas quando a cota "
    "renovar (virada do mês) ou assim que o plano for ampliado no painel do Turso."
)


def _msg_erro_banco(e) -> str:
    """Texto de erro para a tela: troca o BLOCKED cru do Turso por uma explicação."""
    if _is_turso_blocked(e):
        return _MSG_TURSO_BLOQUEADO
    return str(e)


@st.cache_resource
def _turso_estado() -> dict:
    """Estado do bloqueio, compartilhado entre as sessões do processo."""
    return {"bloqueado": False}


def _tela_turso_bloqueado() -> None:
    """Tela amigável quando não dá para abrir o banco (sem réplica local)."""
    st.error("### 🚧 Banco de dados temporariamente indisponível\n\n" + _MSG_TURSO_BLOQUEADO)
    st.info(
        "**O que fazer agora**\n\n"
        "- Para voltar na hora: painel do Turso → *Billing* → ampliar o plano "
        "(ou liberar *overages*).\n"
        "- Sem ampliar: o acesso volta sozinho na renovação mensal da cota.\n"
        "- Os dados estão seguros; só o acesso está pausado."
    )
    if st.button("🔄 Tentar de novo", key="turso_blocked_retry"):
        _get_connection.clear()
        st.rerun()
    st.stop()


# ── Weather Widget ───────────────────────────────────────────────────────────
def _weather_desc_from_code(code):
    if code == 0:              return "☀️", "Céu limpo"
    elif code in (1, 2):       return "🌤️", "Poucas nuvens"
    elif code == 3:            return "☁️", "Nublado"
    elif code in (45, 48):     return "🌫️", "Névoa"
    elif code in (51,53,55):   return "🌦️", "Chuvisco"
    elif code in (61,63,65):   return "🌧️", "Chuva"
    elif code in (80,81,82):   return "🌧️", "Pancadas"
    elif code in (95,96,99):   return "⛈️", "Tempestade"
    else:                      return "🌡️", ""


def _get_weather_quirinopolis_wttr():
    """API de reserva: wttr.in (gratuita, sem chave)."""
    import urllib.request, json
    url = "https://wttr.in/Quirinopolis,GO?format=j1"
    with urllib.request.urlopen(url, timeout=5) as r:
        d = json.loads(r.read())
    cur = d["current_condition"][0]
    temp = round(float(cur["temp_C"]))
    humid = int(cur["humidity"])
    vento = round(float(cur["windspeedKmph"]))
    # mapeia weatherCode do wttr → Open-Meteo aproximado
    wc = int(cur["weatherCode"])
    if wc == 113:   code = 0
    elif wc in (116,):      code = 1
    elif wc in (119,122):   code = 3
    elif wc in (143,248,260): code = 45
    elif wc in (176,263,266,293,296): code = 61
    elif wc in (299,302,305,308):     code = 63
    elif wc in (353,356,359):         code = 80
    elif wc in (200,386,389,392,395): code = 95
    else:                   code = 2
    emoji, desc = _weather_desc_from_code(code)
    today = d["weather"][0]
    min_t = round(float(today["mintempC"]))
    max_t = round(float(today["maxtempC"]))
    sunrise = today["astronomy"][0]["sunrise"]
    sunset  = today["astronomy"][0]["sunset"]
    return {
        "current": {
            "temperature_2m": temp,
            "weathercode": code,
            "relative_humidity_2m": humid,
            "wind_speed_10m": vento,
        },
        "daily": {
            "temperature_2m_max": [max_t] * 6,
            "temperature_2m_min": [min_t] * 6,
            "weathercode": [code] * 6,
            "sunrise": [f"2000-01-01T{sunrise}"] * 6,
            "sunset":  [f"2000-01-01T{sunset}"] * 6,
            "precipitation_probability_max": [int(cur.get("precipMM", 0) > 1) * 60] * 6,
        },
    }


@st.cache_data(ttl=1800)
def get_weather_quirinopolis():
    import urllib.request, json
    # Tenta Open-Meteo primeiro
    try:
        url = (
            "https://api.open-meteo.com/v1/forecast"
            "?latitude=-18.45&longitude=-50.45"
            "&current=temperature_2m,weathercode"
            "&timezone=America%2FSao_Paulo"
        )
        with urllib.request.urlopen(url, timeout=4) as r:
            data = json.loads(r.read())
        temp = round(data["current"]["temperature_2m"])
        code = data["current"]["weathercode"]
        emoji, desc = _weather_desc_from_code(code)
        return temp, emoji, desc
    except Exception:
        pass
    # Reserva: wttr.in
    try:
        wd = _get_weather_quirinopolis_wttr()
        cur = wd["current"]
        temp = round(cur["temperature_2m"])
        emoji, desc = _weather_desc_from_code(int(cur["weathercode"]))
        return temp, emoji, desc
    except Exception:
        return None, "🌡️", ""


@st.cache_data(ttl=1800)
def get_weather_forecast_quirinopolis():
    """Retorna previsão completa de 6 dias para Quirinópolis."""
    import urllib.request, json
    # Tenta Open-Meteo primeiro
    try:
        url = (
            "https://api.open-meteo.com/v1/forecast"
            "?latitude=-18.45&longitude=-50.45"
            "&current=temperature_2m,weathercode,relative_humidity_2m,wind_speed_10m"
            "&daily=temperature_2m_max,temperature_2m_min,weathercode"
            ",sunrise,sunset,precipitation_probability_max"
            "&timezone=America%2FSao_Paulo"
            "&forecast_days=6"
        )
        with urllib.request.urlopen(url, timeout=5) as r:
            return json.loads(r.read())
    except Exception:
        pass
    # Reserva: wttr.in
    try:
        return _get_weather_quirinopolis_wttr()
    except Exception:
        return None


# ── Session State ────────────────────────────────────────────────────────────
if "processed_file" not in st.session_state:
    st.session_state.processed_file = None
if "confirm_reset" not in st.session_state:
    st.session_state.confirm_reset = False
if "authenticated" not in st.session_state:
    st.session_state.authenticated = False
if "login_error" not in st.session_state:
    st.session_state.login_error = False
if "admin_unlocked" not in st.session_state:
    st.session_state.admin_unlocked = False
if "_upload_success_msg" not in st.session_state:
    st.session_state["_upload_success_msg"] = None

# ── Login Screen ─────────────────────────────────────────────────────────────
if not st.session_state.authenticated:
    _DIAS_PT_FULL = ["Segunda", "Terça", "Quarta", "Quinta", "Sexta", "Sábado", "Domingo"]
    _DIAS_PT      = ["Seg", "Ter", "Qua", "Qui", "Sex", "Sáb", "Dom"]

    def _wcode_emoji_login(code):
        if code is None: return "🌡️"
        code = int(code)
        if code == 0:               return "☀️"
        elif code in (1, 2):        return "🌤️"
        elif code == 3:             return "☁️"
        elif code in (45, 48):      return "🌫️"
        elif code in (51,53,55):    return "🌦️"
        elif code in (61,63,65,80,81,82): return "🌧️"
        elif code in (95,96,99):    return "⛈️"
        elif code in (71,73,75,77): return "❄️"
        else:                       return "🌡️"

    def _wcode_desc_login(code):
        if code is None: return ""
        code = int(code)
        if code == 0:               return "Céu limpo"
        elif code in (1, 2):        return "Poucas nuvens"
        elif code == 3:             return "Nublado"
        elif code in (45, 48):      return "Névoa"
        elif code in (51,53,55):    return "Chuvisco"
        elif code in (61,63,65):    return "Chuva"
        elif code in (80,81,82):    return "Pancadas"
        elif code in (95,96,99):    return "Tempestade"
        else:                       return ""


    st.markdown("""
    <style>
    @import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700;800&family=IBM+Plex+Mono:wght@400;500;600&display=swap');
    :root {
""" + _THEME_ROOT_VARS + """
    }
    .stApp {
        background: var(--c-bg);
        font-family: var(--f-sans);
        color: var(--c-text);
    }
    #MainMenu,footer,header{visibility:hidden;}
    .block-container{padding:1.5rem 1rem !important;max-width:100% !important;}
    .stTextInput [data-testid="stTextInputRootElement"],
    .stTextInput [data-baseweb="input"]{
        background:var(--c-surface-2) !important;
        border:1px solid transparent !important;
        border-radius:var(--r-pill) !important;
    }
    .stTextInput input{
        background:transparent !important;
        color:var(--c-text) !important;
        padding:12px 20px !important;
        font-size:1rem !important;
        text-align:center;
        font-family:var(--f-sans) !important;
        letter-spacing:1px;
    }
    .stTextInput input::placeholder{color:var(--c-label) !important;}
    .stTextInput [data-testid="stTextInputRootElement"]:focus-within{border-color:var(--c-text) !important;}
    .stTextInput label{display:none !important;}
    .stForm{border:none !important;padding:0 !important;}
    .stFormSubmitButton>button{
        background:var(--c-ink) !important;
        border:1px solid var(--c-ink) !important;
        border-radius:var(--r-pill) !important;
        color:var(--c-on-ink) !important;
        font-size:0.95rem !important;
        font-weight:600 !important;
        letter-spacing:1.5px !important;
        padding:10px !important;
        font-family:var(--f-sans) !important;
        transition:background .2s !important;
        width:100%;
    }
    .stFormSubmitButton>button p{color:var(--c-on-ink) !important;}
    .stFormSubmitButton>button:hover{filter:brightness(0.92) !important;}
    @media(max-width:640px){.block-container{padding:0.8rem 0.5rem !important;}}
    @keyframes sunSpin {
        from { transform: rotate(0deg); }
        to   { transform: rotate(360deg); }
    }
    @keyframes cloudDrift {
        0%   { transform: translateX(-6px); }
        50%  { transform: translateX(6px); }
        100% { transform: translateX(-6px); }
    }
    @keyframes cloudFloat {
        0%   { transform: translateY(0px); }
        50%  { transform: translateY(-5px); }
        100% { transform: translateY(0px); }
    }
    @keyframes stormFlash {
        0%,100% { filter: drop-shadow(0 6px 16px rgba(0,0,0,0.25)); }
        50%     { filter: drop-shadow(0 0 24px rgba(255,176,32,0.9)); }
    }
    @keyframes snowSpin {
        0%   { transform: rotate(0deg) translateY(0px); }
        50%  { transform: rotate(180deg) translateY(-4px); }
        100% { transform: rotate(360deg) translateY(0px); }
    }
    </style>
    """, unsafe_allow_html=True)

    wd = get_weather_forecast_quirinopolis()
    _now = datetime.now(tz=timezone(timedelta(hours=-3)))
    _hora = _now.strftime("%H:%M")
    _dia_nome = _DIAS_PT_FULL[_now.weekday()]
    _data_fmt  = _now.strftime("%d/%m/%Y")

    if wd:
        cur   = wd["current"]
        daily = wd["daily"]

        temp_cur  = round(cur["temperature_2m"])
        wcode_cur = int(cur["weathercode"])
        humid     = round(cur.get("relative_humidity_2m", 0))
        vento     = round(cur.get("wind_speed_10m", 0))
        emoji_cur = _wcode_emoji_login(wcode_cur)
        desc_cur  = _wcode_desc_login(wcode_cur)

        sunrise_raw = daily["sunrise"][0]
        sunset_raw  = daily["sunset"][0]
        sunrise_t   = sunrise_raw.split("T")[1][:5] if "T" in sunrise_raw else sunrise_raw
        sunset_t    = sunset_raw.split("T")[1][:5]  if "T" in sunset_raw  else sunset_raw
        try:
            sr_h, sr_m = map(int, sunrise_t.split(":"))
            ss_h, ss_m = map(int, sunset_t.split(":"))
            dur_min = (ss_h * 60 + ss_m) - (sr_h * 60 + sr_m)
            dur_str = f"{dur_min // 60}h {dur_min % 60}m"
        except Exception:
            dur_str = ""

        chuva_pct = int(daily["precipitation_probability_max"][0] or 0)

        dias_cards_html = ""
        for i in range(6):
            date_str = daily["time"][i]
            dt_d = datetime.strptime(date_str, "%Y-%m-%d")
            nome_d = "Hoje" if i == 0 else _DIAS_PT[dt_d.weekday()]
            em_d   = _wcode_emoji_login(daily["weathercode"][i])
            tmax   = round(daily["temperature_2m_max"][i])
            tmin   = round(daily["temperature_2m_min"][i])
            bg_d   = "var(--c-accent)" if i == 0 else "var(--c-surface-2)"
            bd_d   = "border:none;"
            fw_d   = "700" if i == 0 else "400"
            # Card "Hoje" em limão: texto sempre preto
            tx_d   = "var(--c-on-accent)" if i == 0 else "var(--c-text)"
            tx2_d  = "var(--c-on-accent)" if i == 0 else "var(--c-text-2)"
            mu_d   = "var(--c-on-accent)" if i == 0 else "var(--c-muted)"
            dias_cards_html += (
                f'<div style="flex:1;background:{bg_d};border-radius:14px;padding:9px 2px;'
                f'text-align:center;{bd_d}">'
                f'<div style="font-size:0.55rem;color:{tx2_d};'
                f'margin-bottom:4px;font-weight:{fw_d};text-transform:uppercase;letter-spacing:0.3px;">{nome_d}</div>'
                f'<div style="font-size:1.1rem;margin:3px 0;'
                f'filter:drop-shadow(0 2px 6px rgba(0,0,0,0.2));">{em_d}</div>'
                f'<div style="font-size:0.78rem;font-weight:700;color:{tx_d};margin-top:2px;">{tmax}°</div>'
                f'<div style="font-size:0.58rem;color:{mu_d};">{tmin}°</div>'
                f'</div>'
            )

        def _wcode_animated_icon(code):
            shadow = "filter:drop-shadow(0 6px 16px rgba(0,0,0,0.25));"
            code = int(code) if code is not None else -1
            if code == 0:
                return (
                    f'<div style="font-size:5rem;line-height:1;margin-bottom:10px;'
                    f'{shadow}display:inline-block;'
                    f'animation:sunSpin 20s linear infinite;">☀️</div>'
                )
            elif code in (1, 2):
                return (
                    f'<div style="position:relative;display:inline-block;'
                    f'width:5.4rem;height:4.8rem;margin-bottom:10px;{shadow}">'
                    f'<div style="position:absolute;top:0;left:0;font-size:3.8rem;'
                    f'animation:sunSpin 20s linear infinite;display:inline-block;">☀️</div>'
                    f'<div style="position:absolute;bottom:0;right:-4px;font-size:3.2rem;'
                    f'animation:cloudDrift 4s ease-in-out infinite;display:inline-block;">☁️</div>'
                    f'</div>'
                )
            elif code == 3:
                return (
                    f'<div style="font-size:5rem;line-height:1;margin-bottom:10px;'
                    f'{shadow}display:inline-block;'
                    f'animation:cloudFloat 4s ease-in-out infinite;">☁️</div>'
                )
            elif code in (45, 48):
                return (
                    f'<div style="font-size:5rem;line-height:1;margin-bottom:10px;'
                    f'{shadow}display:inline-block;'
                    f'animation:cloudFloat 6s ease-in-out infinite;">🌫️</div>'
                )
            elif code in (51, 53, 55, 61, 63, 65, 80, 81, 82):
                em = "🌦️" if code in (51, 53, 55) else "🌧️"
                return (
                    f'<div style="font-size:5rem;line-height:1;margin-bottom:10px;'
                    f'{shadow}display:inline-block;'
                    f'animation:cloudFloat 3.5s ease-in-out infinite;">{em}</div>'
                )
            elif code in (95, 96, 99):
                return (
                    f'<div style="font-size:5rem;line-height:1;margin-bottom:10px;'
                    f'display:inline-block;'
                    f'animation:stormFlash 1.2s ease-in-out infinite;">⛈️</div>'
                )
            elif code in (71, 73, 75, 77):
                return (
                    f'<div style="font-size:5rem;line-height:1;margin-bottom:10px;'
                    f'{shadow}display:inline-block;'
                    f'animation:snowSpin 4s ease-in-out infinite;">❄️</div>'
                )
            else:
                return (
                    f'<div style="font-size:5rem;line-height:1;margin-bottom:10px;'
                    f'{shadow}display:inline-block;">🌡️</div>'
                )

        card_weather = f"""
<div style="
    background:var(--c-surface);
    border-radius:var(--r-card);padding:26px 20px 18px;
    color:var(--c-text);font-family:var(--f-sans);
    position:relative;overflow:hidden;margin-bottom:12px;">
  <div style="position:absolute;top:-55px;right:-55px;width:210px;height:210px;
              border-radius:50%;background:rgba(255,255,255,0.025);pointer-events:none;"></div>
  <div style="position:absolute;bottom:-75px;left:-65px;width:260px;height:260px;
              border-radius:50%;background:rgba(255,255,255,0.015);pointer-events:none;"></div>
  <div style="font-size:0.75rem;color:var(--c-text-2);letter-spacing:0.5px;
              margin-bottom:20px;position:relative;">
    {_dia_nome} &nbsp;·&nbsp; {_data_fmt} &nbsp;·&nbsp; {_hora}
  </div>
  <div style="text-align:center;padding:4px 0 18px;position:relative;">
    {_wcode_animated_icon(wcode_cur)}
    <div style="font-size:4.2rem;font-weight:700;line-height:1;letter-spacing:-2px;
                ">{temp_cur}°</div>
    <div style="font-size:1rem;font-weight:500;color:var(--c-text);margin-top:10px;">{desc_cur}</div>
    <div style="font-size:0.75rem;color:var(--c-muted);margin-top:5px;">📍 Quirinópolis, GO</div>
  </div>
  <div style="display:flex;background:var(--c-surface-2);border-radius:16px;
              padding:14px 6px;margin-bottom:12px;position:relative;">
    <div style="flex:1;text-align:center;border-right:1px solid rgba(255,255,255,0.1);">
      <div style="font-size:1.3rem;margin-bottom:3px;">💧</div>
      <div style="font-size:1.05rem;font-weight:700;">{humid}%</div>
      <div style="font-size:0.6rem;color:var(--c-muted);margin-top:2px;">Umidade</div>
    </div>
    <div style="flex:1;text-align:center;border-right:1px solid rgba(255,255,255,0.1);">
      <div style="font-size:1.3rem;margin-bottom:3px;">💨</div>
      <div style="font-size:1.05rem;font-weight:700;">{vento} km/h</div>
      <div style="font-size:0.6rem;color:var(--c-muted);margin-top:2px;">Vento</div>
    </div>
    <div style="flex:1;text-align:center;">
      <div style="font-size:1.3rem;margin-bottom:3px;">🌧️</div>
      <div style="font-size:1.05rem;font-weight:700;">{chuva_pct}%</div>
      <div style="font-size:0.6rem;color:var(--c-muted);margin-top:2px;">Chuva</div>
    </div>
  </div>
  <div style="background:var(--c-surface-2);border-radius:var(--r-pill);padding:7px 16px;
              display:flex;justify-content:space-between;align-items:center;
              font-size:0.7rem;margin-bottom:14px;position:relative;">
    <span>🌅 {sunrise_t}</span>
    <span style="color:var(--c-muted);font-size:0.58rem;">── {dur_str} ──</span>
    <span>🌇 {sunset_t}</span>
  </div>
  <div style="display:flex;gap:4px;position:relative;">{dias_cards_html}</div>
</div>"""
    else:
        card_weather = f"""
<div style="
    background:var(--c-surface);
    border-radius:var(--r-card);padding:32px 20px;
    color:var(--c-text);font-family:var(--f-sans);
    text-align:center;margin-bottom:12px;">
  <div style="font-size:0.75rem;color:var(--c-muted);margin-bottom:20px;">
    {_dia_nome} &nbsp;·&nbsp; {_data_fmt} &nbsp;·&nbsp; {_hora}</div>
  <div style="font-size:3.5rem;margin:14px 0;
              filter:drop-shadow(0 4px 12px rgba(0,0,0,0.2));">🌡️</div>
  <div style="font-size:0.9rem;color:var(--c-muted);">Clima indisponível</div>
  <div style="font-size:0.72rem;color:var(--c-muted);margin-top:6px;">📍 Quirinópolis, GO</div>
</div>"""

    _, col_login, _ = st.columns([1, 1.5, 1])
    with col_login:
        st.markdown(card_weather, unsafe_allow_html=True)
        import iframe_compat as _stc_login
        _stc_login.html("""<script>
        (function(){
            function disablePwdManager(){
                try{
                    var doc = window.parent.document;
                    doc.querySelectorAll('input, select, textarea').forEach(function(el){
                        el.setAttribute('autocomplete','off');
                        el.setAttribute('data-lpignore','true');
                        el.setAttribute('data-form-type','other');
                    });
                    doc.querySelectorAll('input[type="password"]').forEach(function(el){
                        el.setAttribute('autocomplete','new-password');
                        el.setAttribute('name','camda_pwd_' + Math.random().toString(36).substr(2,9));
                    });
                    doc.querySelectorAll('form').forEach(function(f){
                        f.setAttribute('autocomplete','off');
                    });
                }catch(e){}
            }
            disablePwdManager();
            setTimeout(disablePwdManager, 300);
            setTimeout(disablePwdManager, 800);
            var _obs = new MutationObserver(disablePwdManager);
            try{ _obs.observe(window.parent.document.body,{childList:true,subtree:true}); }catch(e){}
        })();
        </script>
        <script>
        (function(){
            var win = window.parent;
            var doc = win.document;
            var bg = doc.getElementById('parallax-bg');
            if (!bg) {
                bg = doc.createElement('div');
                bg.id = 'parallax-bg';
                bg.style.cssText = 'position:fixed;top:0;left:0;right:0;bottom:0;z-index:-1;' +
                    'background:url("https://raw.githubusercontent.com/LeoLira1/camda-estoque/main/Cerrado.jpg") center center/cover no-repeat;' +
                    'filter:brightness(1.18) sepia(.08);';
                doc.body.insertBefore(bg, doc.body.firstChild);
            }
        })();
        </script>""", height=0)
        with st.form("form_login"):
            senha_input = st.text_input(
                "senha", type="password",
                placeholder="🔑 Senha de acesso",
                label_visibility="collapsed",
            )
            submitted = st.form_submit_button("ENTRAR", use_container_width=True)
            if submitted:
                if _senha_confere(senha_input, ACCESS_PASSWORD):
                    st.session_state.authenticated = True
                    st.session_state.login_error = False
                    st.rerun()
                else:
                    st.session_state.login_error = True
                    st.rerun()

        if not ACCESS_PASSWORD:
            st.markdown(
                '<div style="background:rgba(255,176,32,0.15);border:1px solid rgba(255,176,32,0.35);'
                'border-radius:12px;padding:10px 16px;color:var(--c-warn-ink);text-align:center;'
                'font-size:0.85rem;margin-top:6px;">⚠️ Senha de acesso não configurada. '
                'Defina <b>CAMDA_ACCESS_PASSWORD</b> nos Secrets do app.</div>',
                unsafe_allow_html=True
            )
        elif st.session_state.login_error:
            st.markdown(
                '<div style="background:rgba(255,90,90,0.15);border:1px solid rgba(255,90,90,0.3);'
                'border-radius:12px;padding:8px 16px;color:var(--c-crit);text-align:center;'
                'font-size:0.85rem;margin-top:6px;">❌ Senha incorreta</div>',
                unsafe_allow_html=True
            )

    st.stop()


# ── Calendar Popup ────────────────────────────────────────────────────────────
import iframe_compat as _stc_cal

# Token único por sessão Python — garante que novo login exibe o popup novamente
if "cal_session_token" not in st.session_state:
    st.session_state.cal_session_token = str(int(time.time() * 1000))

_CAL_TODAY = datetime.now(tz=_BRT).date()
_CAL_TOKEN = st.session_state.cal_session_token

_stc_cal.html(f"""
<script>
(function() {{
  var doc = window.parent.document;
  var ss  = window.parent.sessionStorage;
  var SESSION = '{_CAL_TOKEN}';
  var MESES = ["Janeiro","Fevereiro","Março","Abril","Maio","Junho",
               "Julho","Agosto","Setembro","Outubro","Novembro","Dezembro"];
  var DIAS  = ["Seg","Ter","Qua","Qui","Sex","Sáb","Dom"];
  var TY = {_CAL_TODAY.year}, TM = {_CAL_TODAY.month}, TD = {_CAL_TODAY.day};

  var dismissed   = ss.getItem('camda_cal_dismissed') === '1';
  var sameSession = ss.getItem('camda_cal_session')   === SESSION;

  var old = doc.getElementById('camda-cal-overlay');
  if (old) old.remove();
  var oldSt = doc.getElementById('camda-cal-style');
  if (oldSt) oldSt.remove();

  if (dismissed && sameSession) return;

  if (!sameSession) {{
    ss.removeItem('camda_cal_dismissed');
    ss.setItem('camda_cal_session', SESSION);
    ss.setItem('camda_cal_vy', TY);
    ss.setItem('camda_cal_vm', TM);
  }}

  var VY = parseInt(ss.getItem('camda_cal_vy') || TY);
  var VM = parseInt(ss.getItem('camda_cal_vm') || TM);

  var st_el = doc.createElement('style');
  st_el.id = 'camda-cal-style';
  st_el.textContent =
    '#camda-cal-overlay{{position:fixed;inset:0;background:rgba(0,0,0,0.55);' +
    'z-index:99999;display:flex;align-items:center;justify-content:center;backdrop-filter:blur(3px);}}' +
    '#camda-cal-card{{font-family:\\'IBM Plex Sans\\',\\'IBM Plex Sans\\',sans-serif;background:#1C1D21;' +
    'border-radius:24px;padding:28px 28px 20px;color:#F2F2F2;user-select:none;' +
    'width:300px;box-shadow:0 24px 64px rgba(0,0,0,0.35);position:relative;}}' +
    '#camda-cal-close{{position:absolute;top:14px;right:16px;background:none;border:none;' +
    'font-size:1.1rem;color:#8E9096;cursor:pointer;padding:4px 7px;border-radius:6px;' +
    'transition:background .15s,color .15s;line-height:1;}}' +
    '#camda-cal-close:hover{{background:rgba(255,255,255,0.08);color:#F2F2F2;}}' +
    '#camda-cal-bigday{{font-size:5.5rem;font-weight:900;line-height:1;letter-spacing:-3px;}}' +
    '#camda-cal-monthname{{font-size:1rem;font-weight:700;letter-spacing:.12em;text-transform:uppercase;margin-top:4px;}}' +
    '#camda-cal-yeardow{{display:flex;justify-content:space-between;font-size:.85rem;color:#8E9096;margin-top:2px;}}' +
    '.camda-cal-nav{{display:flex;gap:6px;margin-top:14px;}}' +
    '.camda-cal-navbtn{{background:none;border:none;font-size:1.1rem;color:#8E9096;cursor:pointer;' +
    'padding:2px 8px;border-radius:6px;transition:background .15s,color .15s;}}' +
    '.camda-cal-navbtn:hover{{background:rgba(255,255,255,0.08);color:#F2F2F2;}}' +
    '#camda-cal-grid{{display:grid;grid-template-columns:repeat(7,1fr);gap:5px;margin-top:14px;}}' +
    '.c-hdr{{text-align:center;font-size:.6rem;font-weight:600;color:#8E9096;padding-bottom:4px;letter-spacing:.04em;}}' +
    '.c-cell{{display:flex;align-items:center;justify-content:center;aspect-ratio:1;}}' +
    '.c-day{{width:88%;aspect-ratio:1;border-radius:50%;display:flex;align-items:center;' +
    'justify-content:center;font-size:.7rem;font-weight:500;}}' +
    '.c-past{{background:#3A3C43;color:#F2F2F2;}}' +
    '.c-today{{background:#D7F000;color:#111111;font-weight:700;}}' +
    '.c-future{{background:transparent;border:1.5px solid #3A3C43;color:#8E9096;}}';
  doc.head.appendChild(st_el);

  var overlay = doc.createElement('div');
  overlay.id = 'camda-cal-overlay';
  overlay.innerHTML =
    '<div id="camda-cal-card">' +
      '<button id="camda-cal-close">&#x2715;</button>' +
      '<div id="camda-cal-bigday"></div>' +
      '<div id="camda-cal-monthname"></div>' +
      '<div id="camda-cal-yeardow"><span id="camda-cal-year"></span><span id="camda-cal-dow"></span></div>' +
      '<div class="camda-cal-nav">' +
        '<button class="camda-cal-navbtn" id="camda-cal-prev">&#x2039;</button>' +
        '<button class="camda-cal-navbtn" id="camda-cal-next">&#x203a;</button>' +
      '</div>' +
      '<div id="camda-cal-grid"></div>' +
    '</div>';
  doc.body.appendChild(overlay);

  function render() {{
    var firstWd = new Date(VY, VM-1, 1).getDay();
    var offset  = (firstWd + 6) % 7;
    var dim     = new Date(VY, VM, 0).getDate();
    var todayWd = new Date(TY, TM-1, TD).getDay();
    var dowIdx  = todayWd === 0 ? 6 : todayWd - 1;
    doc.getElementById('camda-cal-bigday').textContent = (VY===TY && VM===TM) ? TD : '';
    doc.getElementById('camda-cal-monthname').textContent = MESES[VM-1];
    doc.getElementById('camda-cal-year').textContent = VY;
    doc.getElementById('camda-cal-dow').textContent  = DIAS[dowIdx];
    var h = DIAS.map(function(d){{ return '<div class="c-hdr">'+d+'</div>'; }}).join('');
    for (var i = 0; i < offset; i++) h += '<div class="c-cell"></div>';
    for (var d = 1; d <= dim; d++) {{
      var cls;
      if (VY===TY && VM===TM) {{
        cls = d===TD ? 'c-today' : d<TD ? 'c-past' : 'c-future';
      }} else {{
        cls = new Date(VY,VM-1,d) < new Date(TY,TM-1,TD) ? 'c-past' : 'c-future';
      }}
      h += '<div class="c-cell"><div class="c-day '+cls+'">'+d+'</div></div>';
    }}
    doc.getElementById('camda-cal-grid').innerHTML = h;
  }}

  doc.getElementById('camda-cal-close').addEventListener('click', function() {{
    ss.setItem('camda_cal_dismissed', '1');
    ss.setItem('camda_cal_session', SESSION);
    overlay.remove();
    st_el.remove();
  }});
  doc.getElementById('camda-cal-prev').addEventListener('click', function() {{
    VM--; if (VM < 1) {{ VM = 12; VY--; }}
    ss.setItem('camda_cal_vy', VY);
    ss.setItem('camda_cal_vm', VM);
    render();
  }});
  doc.getElementById('camda-cal-next').addEventListener('click', function() {{
    VM++; if (VM > 12) {{ VM = 1; VY++; }}
    ss.setItem('camda_cal_vy', VY);
    ss.setItem('camda_cal_vm', VM);
    render();
  }});

  render();
}})();
</script>
""", height=0)



# ── CSS ──────────────────────────────────────────────────────────────────────
st.markdown("""
<style>
    @import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700;800&family=IBM+Plex+Mono:wght@400;500;600&display=swap');
    /* ── Tema escuro minimalista: fonte única de verdade da paleta ────────
       Valores vêm de theme.PALETTE. Fundo #111214, cards #1C1D21 sem
       borda (raio 20px), linhas de lista #24262B (raio 12px). O verde-limão
       (--c-accent) é só preenchimento, sempre com texto preto. */
    :root {
""" + _THEME_ROOT_VARS + """
    }
    html, body, .stApp, [data-testid="stAppViewContainer"], [data-testid="stMain"] {
        background: var(--c-bg) !important; color: var(--c-text);
    }
    :root { color-scheme: dark; }
    .stApp { font-family: var(--f-sans); }
    .stApp p, .stApp li, .stApp label, .stApp button, .stApp input, .stApp textarea,
    .stApp [data-testid="stMarkdownContainer"] { font-family: var(--f-sans); }
    .stApp [data-testid="stMarkdownContainer"],
    .stApp [data-testid="stMarkdownContainer"] p,
    .stApp [data-testid="stMarkdownContainer"] li { color: var(--c-text); }
    /* Dentro de botões/abas o rótulo segue a cor do botão (pílula limão → preto) */
    .stApp button [data-testid="stMarkdownContainer"],
    .stApp button [data-testid="stMarkdownContainer"] p,
    .stApp [role="tab"] [data-testid="stMarkdownContainer"] p { color: inherit !important; }
    .stApp [data-testid="stCaptionContainer"],
    .stApp [data-testid="stCaptionContainer"] p { color: var(--c-muted) !important; }
    .stApp [data-testid="stWidgetLabel"] p, .stApp [data-testid="stWidgetLabel"] label {
        color: var(--c-text-2) !important;
    }
    .stApp h1, .stApp h2, .stApp h3, .stApp h4 {
        font-family: var(--f-sans) !important; font-weight: 700 !important;
        letter-spacing: -0.02em; color: var(--c-text);
    }
    ::selection { background: var(--c-accent); color: var(--c-on-accent); }
    /* Números sempre em colunas alinhadas */
    .stApp [style*="IBM Plex Mono"], .stat-value, .stat-value-lg, .tm-info {
        font-variant-numeric: tabular-nums;
    }
    #MainMenu, footer, header { display: none !important; }
    header[data-testid="stHeader"],
    [data-testid="stHeader"] { display: none !important; height: 0 !important; min-height: 0 !important; overflow: hidden !important; }
    [data-testid="stDecoration"],
    div[data-testid="stDecoration"] { display: none !important; height: 0 !important; min-height: 0 !important; overflow: hidden !important; }
    div[data-testid="stToolbar"] { display: none !important; }
    div[data-testid="stStatusWidget"] { display: none !important; }
    .stApp > div:first-child { margin-top: 0 !important; padding-top: 0 !important; }
    /* Streamlit mantém padding no AppViewContainer para reservar espaço do header */
    div[data-testid="stAppViewContainer"], .stAppViewContainer {
        padding-top: 0 !important;
        margin-top: 0 !important;
    }
    section.main, [data-testid="stMain"] { padding-top: 0 !important; margin-top: 0 !important; }
    .block-container { padding: 0 0.8rem !important; max-width: 100% !important; }
    div[data-testid="stMainBlockContainer"] { padding-top: 0 !important; margin-top: 0 !important; }
    div[data-testid="stAppViewBlockContainer"] { padding-top: 0 !important; margin-top: 0 !important; }
    div[data-testid="stVerticalBlock"] > div:first-child { padding-top: 0 !important; margin-top: 0 !important; }
    /* Remove o gap do flex container principal para eliminar espaço entre elementos do topo */
    [data-testid="stMainBlockContainer"] > div > [data-testid="stVerticalBlock"],
    [data-testid="stAppViewBlockContainer"] > div > [data-testid="stVerticalBlock"] {
        gap: 0 !important;
    }
    /* Normaliza containers invisíveis de injeção (sem remover o <style> global). */
    div[data-testid="stMarkdownContainer"]:empty,
    div[data-testid="stElementContainer"]:has(> div[data-testid="stMarkdownContainer"]:empty) {
        display: none !important;
        height: 0 !important;
        min-height: 0 !important;
        margin: 0 !important;
        padding: 0 !important;
        overflow: hidden !important;
    }
    div[data-testid="stElementContainer"]:has(> div[data-testid="stMarkdownContainer"] > style),
    div[data-testid="stElementContainer"]:has(> div[data-testid="stMarkdownContainer"] > script),
    div[data-testid="stElementContainer"]:has(iframe[height="0"]),
    div[data-testid="stElementContainer"]:has(iframe[style*="height: 0"]),
    div[data-testid="stElementContainer"]:has(iframe[data-camda-collapse]) {
        margin: 0 !important;
        padding: 0 !important;
        min-height: 0 !important;
        height: 0 !important;
        line-height: 0 !important;
        overflow: hidden !important;
    }
    .main-title {
        font-family: var(--f-sans); font-weight: 800; font-size: 1.6rem;
        color: var(--c-text); text-align: center; margin: 0.3rem 0;
    }
    /* Elimina espaço do Streamlit acima do header compacto */
    div[data-testid="stVerticalBlock"] > div:has(.camda-topbar) {
        margin-top: 0 !important; padding-top: 0 !important;
    }
    div[data-testid="stVerticalBlock"] > div:has(.stTextInput) {
        margin-top: 0 !important; padding-top: 0 !important;
    }
    .sub-title {
        font-family: var(--f-mono); font-size: 0.7rem;
        color: var(--c-muted); text-align: center; margin-bottom: 0.5rem;
    }
    .sync-badge {
        font-family: var(--f-mono); font-size: 0.55rem;
        color: var(--c-label); text-align: center; margin-bottom: 0.5rem;
    }
    /* ── Grade de métricas: 2 colunas no celular, 3+ em telas maiores ──── */
    .stat-row {
        display: grid; gap: 10px; margin-bottom: 0.75rem;
        grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
    }
    .stat-card {
        position: relative; min-width: 0;
        background: var(--c-surface); border: none; border-radius: var(--r-card);
        padding: 14px 16px 16px; text-align: left;
        display: flex; flex-direction: column-reverse; justify-content: flex-end; gap: 6px;
    }
    .stat-value {
        font-family: var(--f-sans); font-size: 1.6rem;
        font-weight: 700; color: var(--c-text); line-height: 1.1;
        letter-spacing: -0.02em;
    }
    .stat-value.green { color: var(--c-ok); }
    .stat-value.red { color: var(--c-crit); }
    .stat-value.amber { color: var(--c-warn); }
    .stat-value.purple { color: var(--c-purple); }
    .stat-value.blue { color: var(--c-info); }
    .stat-label {
        font-family: var(--f-sans); font-size: 0.66rem; color: var(--c-label);
        text-transform: uppercase; letter-spacing: 0.08em; font-weight: 600;
    }
    /* Card TOTAL em limão: ícone e seta em círculos de contorno preto */
    .stat-card.stat-hero { background: var(--c-accent); padding-top: 52px; }
    .stat-card.stat-hero .stat-value { color: var(--c-on-accent) !important; }
    .stat-card.stat-hero .stat-label { color: var(--c-on-accent); opacity: .72; }
    .stat-hero-ic, .stat-hero-arrow {
        position: absolute; top: 12px; width: 30px; height: 30px; border-radius: 50%;
        border: 1.5px solid var(--c-on-accent); color: var(--c-on-accent);
        display: flex; align-items: center; justify-content: center;
    }
    .stat-hero-ic { left: 14px; }
    .stat-hero-arrow { right: 14px; }
    .stat-hero-ic svg, .stat-hero-arrow svg { width: 15px; height: 15px; }
    /* ── Treemap tiles ─────────────────────────────────────────────────── */
    .tm-wrap { display: flex; flex-wrap: wrap; gap: 10px; }
    .tm-tile {
        width: 150px; height: auto; min-height: 120px;
        border-radius: 16px; padding: 0; margin: 0;
        display: flex; flex-direction: column;
        justify-content: flex-start; align-items: flex-start;
        overflow: visible; box-sizing: border-box;
        position: relative; cursor: pointer; outline: none;
    }
    .tm-name {
        font-size: 0.875rem; font-weight: 600; text-align: left; width: 100%;
        white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
        margin-bottom: 4px; color: var(--c-text);
    }
    .tm-info {
        font-size: 1.625rem; line-height: 1.1;
        font-family: var(--f-sans);
        font-weight: 700; margin-bottom: 8px;
    }
    .tm-av { font-size: 0.5rem; font-weight: 700; margin-top: 2px; }
    /* ── Expander: card escuro sem borda ───────────────────────────────── */
    [data-testid="stExpander"] {
        background: var(--c-surface) !important;
        border: none !important;
        border-radius: var(--r-card) !important;
    }
    [data-testid="stExpander"] details {
        border: none !important; background: transparent !important;
        border-radius: var(--r-card) !important;
    }
    [data-testid="stExpander"] summary {
        background: transparent !important;
        color: var(--c-text) !important;
        border-radius: var(--r-card) !important;
    }
    [data-testid="stExpander"] summary:hover {
        background: rgba(255,255,255,0.03) !important;
        color: var(--c-text) !important;
    }
    [data-testid="stExpander"] summary p,
    [data-testid="stExpander"] summary span {
        color: var(--c-text) !important; font-weight: 600;
    }
    [data-testid="stExpander"] summary svg { color: var(--c-text) !important; }
    .stat-value-lg {
        font-family: var(--f-sans); font-size: 2rem;
        font-weight: 700; color: var(--c-text); line-height: 1.05;
        letter-spacing: -0.02em;
    }
    .stat-value-lg.red { color: var(--c-crit); }
    .stat-value-lg.amber { color: var(--c-warn); }
    .stat-value-lg.blue { color: var(--c-info); }
    .stat-value-lg.green { color: var(--c-ok); }
    /* ── Widgets nativos: alertas, tabelas, campos, botões ────────────── */
    /* st.info/success/warning/error: card escuro + filete lateral na cor do
       status (1.59: o fundo colorido fica no stAlertContainer). */
    .stApp [data-testid="stAlertContainer"] {
        background: var(--c-surface-2) !important;
        border: none !important;
        border-left: 4px solid var(--c-info) !important;
        border-radius: var(--r-row) !important; color: var(--c-text) !important;
    }
    .stApp [data-testid="stAlertContainer"]:has([data-testid="stAlertContentSuccess"]) { border-left-color: var(--c-ok) !important; }
    .stApp [data-testid="stAlertContainer"]:has([data-testid="stAlertContentWarning"]) { border-left-color: var(--c-warn) !important; }
    .stApp [data-testid="stAlertContainer"]:has([data-testid="stAlertContentError"])   { border-left-color: var(--c-crit) !important; }
    .stApp [data-testid="stAlertContainer"] [data-testid="stMarkdownContainer"] p { color: var(--c-text) !important; }
    .stApp [data-testid="stDataFrame"], .stApp [data-testid="stTable"] {
        border: none; border-radius: var(--r-row); overflow: hidden;
        background: var(--c-surface-2);
    }
    .stApp [data-testid="stMetric"] {
        background: var(--c-surface); border-radius: var(--r-card); padding: 12px 16px;
    }
    .stApp [data-testid="stMetricLabel"] p {
        color: var(--c-label) !important; text-transform: uppercase;
        font-size: 0.68rem !important; letter-spacing: .08em; font-weight: 600;
    }
    .stApp [data-testid="stMetricValue"] { color: var(--c-text) !important; font-weight: 700; }
    /* Campos: escuros, cantos arredondados, sem contorno pesado */
    .stApp [data-baseweb="input"], .stApp [data-baseweb="select"] > div,
    .stApp [data-baseweb="textarea"], .stApp [data-testid="stTextInputRootElement"],
    .stApp [data-testid="stNumberInputContainer"], .stApp [data-testid="stDateInputField"] {
        background: var(--c-surface-2) !important;
        border-color: var(--c-line) !important;
        border-radius: var(--r-row) !important;
    }
    .stApp input, .stApp textarea { color: var(--c-text) !important; }
    .stApp input::placeholder, .stApp textarea::placeholder { color: var(--c-label) !important; }
    /* Botões em pílula limão com texto preto (--c-ink = limão no tema escuro) */
    .stApp [data-testid="stBaseButton-secondary"],
    .stApp [data-testid="stBaseButton-secondaryFormSubmit"],
    .stApp [data-testid="stBaseButton-primary"],
    .stApp [data-testid="stBaseButton-primaryFormSubmit"],
    .stApp [data-testid="stDownloadButton"] button,
    .stApp [data-testid="stFormSubmitButton"] button {
        background: var(--c-ink) !important;
        border: 1px solid var(--c-ink) !important;
        color: var(--c-on-ink) !important;
        border-radius: var(--r-pill) !important;
        font-weight: 600 !important;
        box-shadow: none !important;
    }
    .stApp [data-testid="stBaseButton-secondary"] p,
    .stApp [data-testid="stBaseButton-secondaryFormSubmit"] p,
    .stApp [data-testid="stBaseButton-primary"] p,
    .stApp [data-testid="stBaseButton-primaryFormSubmit"] p,
    .stApp [data-testid="stDownloadButton"] button p,
    .stApp [data-testid="stFormSubmitButton"] button p { color: var(--c-on-ink) !important; }
    .stApp [data-testid="stBaseButton-secondary"]:hover,
    .stApp [data-testid="stBaseButton-secondaryFormSubmit"]:hover,
    .stApp [data-testid="stDownloadButton"] button:hover {
        filter: brightness(0.92);
    }
    /* Primário: pílula limão com texto preto (ação principal da tela) */
    .stApp [data-testid="stBaseButton-primary"],
    .stApp [data-testid="stBaseButton-primaryFormSubmit"] {
        background: var(--c-accent) !important; border-color: var(--c-accent) !important;
        color: var(--c-on-accent) !important;
    }
    .stApp [data-testid="stBaseButton-primary"] p,
    .stApp [data-testid="stBaseButton-primaryFormSubmit"] p { color: var(--c-on-accent) !important; }
    .stApp [data-testid="stBaseButton-primary"]:hover,
    .stApp [data-testid="stBaseButton-primaryFormSubmit"]:hover { filter: brightness(0.95); }
    .stApp [data-testid="stBaseButton-tertiary"] { color: var(--c-text) !important; }
    .stApp button:disabled { opacity: .45 !important; }
    .stApp button:focus-visible { outline: 2px solid var(--c-text) !important; outline-offset: 2px; }
    .stApp input:focus, .stApp textarea:focus { caret-color: var(--c-text); }
    hr, .stApp [data-testid="stDivider"] { border-color: var(--c-line) !important; }
    /* ── Pills genéricos (st.pills / segmented): pílula limão na ativa ── */
    .stApp [data-testid="stBaseButton-pills"],
    .stApp [data-testid="stBaseButton-segmented_control"] {
        background: transparent !important; border: 1px solid var(--c-line-2) !important;
        color: var(--c-text) !important; border-radius: var(--r-pill) !important;
    }
    .stApp [data-testid="stBaseButton-pillsActive"],
    .stApp [data-testid="stBaseButton-segmented_controlActive"] {
        background: var(--c-ink) !important; border: 1px solid var(--c-ink) !important;
        color: var(--c-on-ink) !important; border-radius: var(--r-pill) !important;
    }
    .stApp [data-testid="stBaseButton-pillsActive"] p,
    .stApp [data-testid="stBaseButton-segmented_controlActive"] p { color: var(--c-on-ink) !important; }
    /* ── Streamlit tabs (st.tabs internos): pílulas ──────────────────── */
    .stTabs [data-baseweb="tab-list"] {
        flex-wrap: nowrap !important;
        overflow-x: auto;
        -webkit-overflow-scrolling: touch;
        scrollbar-width: none;
    }
    .stTabs [data-baseweb="tab-list"]::-webkit-scrollbar { display: none; }
    .stTabs [data-baseweb="tab-list"] { gap: 4px !important; padding: 4px 0 !important; }
    /* Streamlit <=1.58 usa [data-baseweb="tab"]; >=1.59 (react-aria) usa
       [data-testid="stTab"] — os dois seletores mantêm o visual nas duas
       gerações de DOM. */
    .stTabs [data-baseweb="tab"],
    .stTabs [data-testid="stTab"] {
        color: var(--c-text-2) !important;
        background: transparent !important;
        border: none !important;
        border-radius: var(--r-pill) !important;
        padding: 7px 14px !important;
        font-weight: 500 !important;
        transition: color 0.15s, background 0.15s !important;
        margin-bottom: 0 !important;
        white-space: nowrap;
    }
    .stTabs [data-baseweb="tab"]:hover,
    .stTabs [data-testid="stTab"]:hover { color: var(--c-text) !important; background: rgba(255,255,255,0.05) !important; }
    .stTabs [data-baseweb="tab"][aria-selected="true"],
    .stTabs [data-testid="stTab"][aria-selected="true"] {
        color: var(--c-on-ink) !important;
        background: var(--c-ink) !important;
        box-shadow: none !important;
    }
    .stTabs [data-baseweb="tab"][aria-selected="true"] p,
    .stTabs [data-testid="stTab"][aria-selected="true"] p { color: var(--c-on-ink) !important; }
    .stTabs [data-baseweb="tab-list"] { border-bottom: none !important; }
    .stTabs [data-baseweb="tab-highlight"] { display: none !important; }
    .stTabs [data-baseweb="tab-border"] { display: none !important; }
    .stTabs .react-aria-SelectionIndicator { display: none !important; }
    /* ── Navegação principal do dashboard (st.pills key=dash_nav) ────────
       Pílulas: a ativa limão com texto preto, as outras sem fundo. As
       pills quebram linha (todas visíveis de uma vez, sem setas). */
    div.st-key-dash_nav {
        margin: 4px 0 14px 0;
    }
    div.st-key-dash_nav [data-testid="stButtonGroup"] {
        display: flex;
        flex-wrap: wrap;
        gap: 4px 2px !important;
        padding: 0;
    }
    div.st-key-dash_nav button {
        color: var(--c-text-2) !important;
        background: transparent !important;
        border: none !important;
        border-radius: var(--r-pill) !important;
        padding: 7px 13px !important;
        font-family: var(--f-sans) !important;
        font-weight: 500 !important;
        font-size: 0.85rem !important;
        min-height: 0 !important;
        box-shadow: none !important;
        transition: color 0.15s, background 0.15s !important;
    }
    div.st-key-dash_nav button p { font-size: inherit !important; color: inherit !important; }
    div.st-key-dash_nav button:hover {
        color: var(--c-text) !important;
        background: rgba(255,255,255,0.06) !important;
    }
    div.st-key-dash_nav button[data-testid="stBaseButton-pillsActive"],
    div.st-key-dash_nav button[kind="pillsActive"],
    div.st-key-dash_nav button[data-selected],
    div.st-key-dash_nav [role="radio"][aria-checked="true"],
    div.st-key-dash_nav [role="option"][aria-selected="true"] {
        color: var(--c-on-ink) !important;
        background: var(--c-ink) !important;
        border: none !important;
        box-shadow: none !important;
        font-weight: 600 !important;
    }
    div.st-key-dash_nav button:focus-visible {
        outline: 2px solid var(--c-text) !important; outline-offset: 2px;
    }
    /* ── Blindagem: painel de aba inativo nunca fica visível ───────────
       O esconder padrão depende de CSS gerado em runtime pelo frontend do
       Streamlit; se ele falhar (versão nova, cache velho, navegador
       antigo), os 19 painéis empilham na página. Estas regras estáticas
       cobrem o DOM antigo (hidden) e o novo (inert/data-inert). */
    .stTabs [data-baseweb="tab-panel"][hidden],
    .stTabs [role="tabpanel"][hidden],
    .stTabs [data-inert="true"],
    .stTabs [inert] {
        display: none !important;
    }
    /* ── Telas médias: 3 colunas fixas na grade de métricas ───────────── */
    @media (max-width: 900px) and (min-width: 641px) {
        .stat-row { grid-template-columns: repeat(3, minmax(0, 1fr)); }
    }
    /* ── Mobile (≤640px) ───────────────────────────────────────────────── */
    @media (max-width: 640px) {
        .block-container { padding: 0.3rem 0.6rem !important; }
        .main-title { font-size: 1.2rem; }
        .stat-row { grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px; }
        .stat-card { padding: 12px 14px 14px; border-radius: 18px; }
        .stat-card.stat-hero { padding-top: 48px; }
        .stat-value { font-size: 1.35rem; }
        .stat-value-lg { font-size: 1.6rem; }
        .stat-label { font-size: 0.62rem; letter-spacing: 0.06em; }
        .stTabs [data-baseweb="tab"],
        .stTabs [data-testid="stTab"] {
            padding: 6px 10px !important;
            font-size: 0.72rem !important;
        }
        div.st-key-dash_nav button {
            padding: 6px 10px !important;
            font-size: 0.74rem !important;
        }
        .tm-tile { width: calc(50% - 5px); min-width: 130px; height: auto; min-height: 110px; }
    }
    /* ── cardPop — entrada cascata nos tiles do Mapa Estoque ─────────── */
    @keyframes cardPop {
        from { opacity: 0; transform: scale(0.85) translateY(10px); }
        to   { opacity: 1; transform: scale(1) translateY(0); }
    }
    .tm-tile {
        animation: cardPop 0.4s ease both;
        transition: all 0.25s ease;
    }
    .tm-tile:hover {
        background: var(--c-surface-2) !important;
        transform: translateY(-2px) !important;
        box-shadow: 0 8px 22px rgba(0,0,0,0.08) !important;
        z-index: 1;
    }
    .tm-cod {
        display: none;
        font-size: 0.5rem; opacity: 0.75;
        margin-top: 2px; overflow: hidden;
        text-overflow: ellipsis; white-space: nowrap;
    }
    .tm-tile:hover .tm-cod { display: block; }
    /* ── Popup nome completo ao clicar/focar no tile (CSS puro, sem JS) ── */
    .tm-tile:focus { z-index: 100; box-shadow: 0 0 0 2px var(--c-text), 0 8px 24px rgba(0,0,0,0.12) !important; }
    .tm-popup {
        display: none;
        position: absolute;
        top: calc(100% + 8px);
        left: 50%; transform: translateX(-50%);
        background: var(--c-surface-2);
        color: var(--c-text);
        padding: 8px 14px;
        border-radius: var(--r-row);
        font-size: 0.8rem; font-weight: 600;
        line-height: 1.4; text-align: center;
        white-space: normal;
        min-width: 180px; max-width: 260px;
        z-index: 9999;
        box-shadow: 0 10px 30px rgba(0,0,0,0.16);
        pointer-events: none;
    }
    .tm-popup-code {
        font-size: 0.62rem; color: var(--c-muted);
        font-family: var(--f-mono);
        margin-bottom: 4px; letter-spacing: 0.5px;
    }
    .tm-tile:focus .tm-popup { display: block; }
    .tm-tile:nth-child(1)  { animation-delay: 0.03s; }
    .tm-tile:nth-child(2)  { animation-delay: 0.06s; }
    .tm-tile:nth-child(3)  { animation-delay: 0.09s; }
    .tm-tile:nth-child(4)  { animation-delay: 0.12s; }
    .tm-tile:nth-child(5)  { animation-delay: 0.15s; }
    .tm-tile:nth-child(6)  { animation-delay: 0.18s; }
    .tm-tile:nth-child(7)  { animation-delay: 0.21s; }
    .tm-tile:nth-child(8)  { animation-delay: 0.24s; }
    .tm-tile:nth-child(9)  { animation-delay: 0.27s; }
    .tm-tile:nth-child(10) { animation-delay: 0.30s; }
    .tm-tile:nth-child(11) { animation-delay: 0.33s; }
    .tm-tile:nth-child(12) { animation-delay: 0.36s; }
    .tm-tile:nth-child(13) { animation-delay: 0.39s; }
    .tm-tile:nth-child(14) { animation-delay: 0.42s; }
    .tm-tile:nth-child(15) { animation-delay: 0.45s; }
    .tm-tile:nth-child(16) { animation-delay: 0.48s; }
    .tm-tile:nth-child(17) { animation-delay: 0.51s; }
    .tm-tile:nth-child(18) { animation-delay: 0.54s; }
    .tm-tile:nth-child(19) { animation-delay: 0.57s; }
    .tm-tile:nth-child(20) { animation-delay: 0.60s; }
    /* ── Animações de validade nos tiles do Mapa Estoque ─────────────── */
    @keyframes blink-urgent {
        0%, 100% { border-color: var(--c-crit); box-shadow: 0 0 0 0 rgba(255,90,90,0); }
        50%       { border-color: var(--c-crit); box-shadow: 0 0 0 4px rgba(255,90,90,0.25); }
    }
    @keyframes blink-expiring {
        0%, 100% { border-color: var(--c-warn); box-shadow: 0 0 0 0 rgba(255,176,32,0); }
        50%       { border-color: var(--c-warn); box-shadow: 0 0 0 4px rgba(255,176,32,0.25); }
    }
    .tm-tile.card-urgent {
        animation: cardPop 0.4s ease both, blink-urgent 0.8s ease-in-out 0.5s infinite;
        border: 2px solid var(--c-crit) !important;
    }
    .tm-tile.card-expiring {
        animation: cardPop 0.4s ease both, blink-expiring 1.2s ease-in-out 0.5s infinite;
        border: 2px solid var(--c-warn) !important;
    }
    /* ── Transição suave entre abas ───────────────────────────────────── */
    @keyframes tabFadeIn {
        from { opacity: 0; transform: translateY(10px); }
        to   { opacity: 1; transform: translateY(0); }
    }
    [data-baseweb="tab-panel"],
    .stTabs [role="tabpanel"]:not([inert]):not([data-inert="true"]) {
        animation: tabFadeIn 0.3s ease both;
    }
    /* ── Campo em foco: anel discreto em grafite ──────────────────────── */
    .stTextInput input:focus {
        box-shadow: none !important;
        transition: all 0.2s ease;
    }
    .stApp [data-baseweb="input"]:focus-within,
    .stApp [data-testid="stTextInputRootElement"]:focus-within {
        border-color: var(--c-text) !important;
    }
    /* ── Hover nos cards stat-card ────────────────────────────────────── */
    .stat-card {
        transition: transform 0.15s ease, box-shadow 0.15s ease;
    }
    .stat-card:hover {
        transform: translateY(-2px);
        box-shadow: 0 6px 18px rgba(0,0,0,0.06);
    }
    /* ── Hover nos itens Repor na Loja ────────────────────────────────── */
    .repor-item {
        transition: background 0.2s ease, transform 0.15s ease;
    }
    .repor-item:hover {
        background: var(--c-surface-2) !important;
        transform: translateX(4px);
    }
    /* ── Respeitar prefers-reduced-motion ─────────────────────────────── */
    @media (prefers-reduced-motion: reduce) {
        * { animation-duration: 0.01ms !important; transition-duration: 0.01ms !important; }
    }
    /* ── Fix mobile: impede que toque em gráfico Plotly abra teclado ───── */
    .stPlotlyChart input,
    .js-plotly-plot input,
    .plotly input {
        display: none !important;
        pointer-events: none !important;
    }
    /* ── Botão de scroll das abas — seletores multi-versão ────────────── */
    [data-testid="stTabScrollRightButton"],
    [data-testid="stTabScrollLeftButton"],
    [data-testid="stTabs"] button[aria-label="scroll right"],
    [data-testid="stTabs"] button[aria-label="scroll left"],
    [data-testid="stTabs"] [aria-label="Scroll tab list right"],
    [data-testid="stTabs"] [aria-label="Scroll tab list left"] {
        width: 36px !important;
        height: 36px !important;
        min-width: 36px !important;
        border-radius: 50% !important;
        background: var(--c-ink) !important;
        border: none !important;
        color: var(--c-on-ink) !important;
        box-shadow: 0 4px 12px rgba(0,0,0,0.15) !important;
        transition: all 0.2s ease !important;
        display: flex !important;
        align-items: center !important;
        justify-content: center !important;
        z-index: 30 !important;
    }
    [data-testid="stTabScrollRightButton"]:hover,
    [data-testid="stTabScrollLeftButton"]:hover,
    [data-testid="stTabs"] button[aria-label="scroll right"]:hover,
    [data-testid="stTabs"] button[aria-label="scroll left"]:hover,
    [data-testid="stTabs"] [aria-label="Scroll tab list right"]:hover,
    [data-testid="stTabs"] [aria-label="Scroll tab list left"]:hover {
        transform: scale(1.06) !important;
    }
    [data-testid="stTabScrollRightButton"] svg,
    [data-testid="stTabScrollLeftButton"] svg,
    [data-testid="stTabs"] button[aria-label="scroll right"] svg,
    [data-testid="stTabs"] button[aria-label="scroll left"] svg,
    [data-testid="stTabs"] [aria-label="Scroll tab list right"] svg,
    [data-testid="stTabs"] [aria-label="Scroll tab list left"] svg {
        fill: var(--c-on-ink) !important;
        width: 18px !important;
        height: 18px !important;
    }
</style>
""", unsafe_allow_html=True)

# ── Injetar JS: desabilitar gerenciador de senhas em todos os inputs ──────────
import iframe_compat as _stc_global
_stc_global.html("""<script>
(function() {
  // Colapsa o próprio iframe e até 3 containers pai imediatos (sem subir ao stVerticalBlock)
  try {
    var _fe = window.frameElement;
    if (_fe) {
      _fe.style.cssText = 'display:none!important;height:0!important;width:0!important;border:none!important;position:absolute!important;';
      var _p = _fe.parentElement;
      var _STOP = /stVerticalBlock|stMain|stApp|block-container|stAppView/;
      for (var _i = 0; _i < 3; _i++) {
        if (!_p || _p === document.body) break;
        var _tid = (_p.getAttribute && _p.getAttribute('data-testid')) || '';
        var _cls = _p.className || '';
        if (_STOP.test(_tid) || _STOP.test(_cls)) break;
        _p.style.height = '0';
        _p.style.minHeight = '0';
        _p.style.margin = '0';
        _p.style.padding = '0';
        _p.style.overflow = 'hidden';
        _p.style.lineHeight = '0';
        _p = _p.parentElement;
      }
    }
  } catch(_e) {}
  // Tenta acessar tanto window.parent quanto window.top
  var _docs = [];
  try { if (window.parent && window.parent.document) _docs.push(window.parent.document); } catch(e) {}
  try { if (window.top && window.top.document && window.top.document !== (_docs[0]||null)) _docs.push(window.top.document); } catch(e) {}
  if (_docs.length === 0) return;

  function applyAttrs(el) {
    el.setAttribute('autocomplete', 'new-password');
    el.setAttribute('autocorrect', 'off');
    el.setAttribute('autocapitalize', 'off');
    el.setAttribute('spellcheck', 'false');
    el.setAttribute('data-lpignore', 'true');
    el.setAttribute('data-form-type', 'other');
    el.setAttribute('data-1p-ignore', 'true');
  }

  function disablePasswordManager() {
    _docs.forEach(function(doc) {
      try {
        doc.querySelectorAll('input, select, textarea').forEach(applyAttrs);
        doc.querySelectorAll('form').forEach(function(f) {
          f.setAttribute('autocomplete', 'off');
        });
      } catch(e) {}
    });
  }

  // Roda imediatamente e com interval agressivo nos primeiros 2 min
  disablePasswordManager();
  var _count = 0;
  var _iv = setInterval(function() {
    disablePasswordManager();
    _count++;
    if (_count > 400) clearInterval(_iv); // para após ~2min
  }, 300);

  // MutationObserver como backup
  _docs.forEach(function(doc) {
    try {
      var obs = new MutationObserver(disablePasswordManager);
      obs.observe(doc.body, { childList: true, subtree: true });
    } catch(e) {}
  });
})();
</script>""", height=0)

# ── Injetar JS: contadores animados nos KPI metrics ──────────────────────────
# Evita criar um container Markdown vazio antes do header no topo.
_stc_global.html("""
<script>
(function() {
  // Colapsa o próprio iframe e seus containers pai
  try {
    var _fe2 = window.frameElement;
    if (_fe2) {
      _fe2.style.cssText = 'display:none!important;height:0!important;width:0!important;border:none!important;position:absolute!important;';
      var _p2 = _fe2.parentElement;
      var _STOP2 = /stVerticalBlock|stMain|stApp|block-container|stAppView/;
      for (var _i2 = 0; _i2 < 3; _i2++) {
        if (!_p2 || _p2 === document.body) break;
        var _tid2 = (_p2.getAttribute && _p2.getAttribute('data-testid')) || '';
        var _cls2 = _p2.className || '';
        if (_STOP2.test(_tid2) || _STOP2.test(_cls2)) break;
        _p2.style.height = '0';
        _p2.style.minHeight = '0';
        _p2.style.margin = '0';
        _p2.style.padding = '0';
        _p2.style.overflow = 'hidden';
        _p2.style.lineHeight = '0';
        _p2 = _p2.parentElement;
      }
    }
  } catch(_e2) {}
  function animateCounters() {
    var metrics = document.querySelectorAll('[data-testid="metric-value"]');
    metrics.forEach(function(el) {
      var raw = el.textContent.trim();
      var num = parseInt(raw.replace(/\\D/g, ''), 10);
      if (isNaN(num) || num === 0) return;
      var duration = 1200;
      var start = performance.now();
      var suffix = raw.replace(/[\\d,\\.]/g, '').trim();
      function step(now) {
        var progress = Math.min((now - start) / duration, 1);
        var ease = progress === 1 ? 1 : 1 - Math.pow(2, -10 * progress);
        el.textContent = Math.round(ease * num) + (suffix ? ' ' + suffix : '');
        if (progress < 1) requestAnimationFrame(step);
        else el.textContent = raw;
      }
      requestAnimationFrame(step);
    });
  }
  var observer = new MutationObserver(function() {
    if (document.querySelector('[data-testid="metric-value"]')) {
      observer.disconnect();
      animateCounters();
    }
  });
  observer.observe(document.body, { childList: true, subtree: true });
})();
</script>
""", height=0)

# ── Injetar JS: sentinela das abas ───────────────────────────────────────────
# Se mais de um painel de aba ficar visível ao mesmo tempo (falha do CSS de
# runtime do Streamlit), força a exibição apenas do painel da aba selecionada.
_stc_global.html("""
<script>
(function() {
  try {
    var _fe3 = window.frameElement;
    if (_fe3) {
      _fe3.style.cssText = 'display:none!important;height:0!important;width:0!important;border:none!important;position:absolute!important;';
      var _p3 = _fe3.parentElement;
      var _STOP3 = /stVerticalBlock|stMain|stApp|block-container|stAppView/;
      for (var _i3 = 0; _i3 < 3; _i3++) {
        if (!_p3 || _p3 === document.body) break;
        var _tid3 = (_p3.getAttribute && _p3.getAttribute('data-testid')) || '';
        var _cls3 = _p3.className || '';
        if (_STOP3.test(_tid3) || _STOP3.test(_cls3)) break;
        _p3.style.height = '0';
        _p3.style.minHeight = '0';
        _p3.style.margin = '0';
        _p3.style.padding = '0';
        _p3.style.overflow = 'hidden';
        _p3.style.lineHeight = '0';
        _p3 = _p3.parentElement;
      }
    }
  } catch(_e3) {}

  var doc;
  try { doc = window.parent.document; } catch(e) { return; }
  if (!doc) return;

  function panelsOf(tabs, list) {
    // Streamlit >= 1.59: painéis são irmãos do [role="tablist"]
    var out = [];
    var sibs = list.parentElement ? list.parentElement.children : [];
    for (var j = 0; j < sibs.length; j++) {
      if (sibs[j] !== list && sibs[j].tagName === 'DIV') out.push(sibs[j]);
    }
    if (out.length > 0) return out;
    // Streamlit <= 1.58 (BaseWeb)
    return Array.prototype.slice.call(tabs.querySelectorAll('[data-baseweb="tab-panel"]'));
  }

  function fixTabPanels() {
    try {
      doc.querySelectorAll('[data-testid="stTabs"]').forEach(function(tabs) {
        var list = tabs.querySelector('[role="tablist"], [data-baseweb="tab-list"]');
        if (!list) return;
        var btns = list.querySelectorAll('[role="tab"]');
        var selIdx = -1;
        for (var i = 0; i < btns.length; i++) {
          if (btns[i].getAttribute('aria-selected') === 'true') { selIdx = i; break; }
        }
        if (selIdx < 0) return;
        var panels = panelsOf(tabs, list);
        if (panels.length !== btns.length) return; // estrutura inesperada: não mexe
        var nVis = 0;
        panels.forEach(function(p) {
          if (getComputedStyle(p).display !== 'none') nVis++;
        });
        if (nVis > 1) {
          // anomalia: painéis empilhados — mostra só o da aba selecionada
          panels.forEach(function(p, i) {
            p.style.display = (i === selIdx) ? '' : 'none';
          });
        } else if (panels[selIdx].style.display === 'none') {
          // desfaz um display:none nosso que tenha ficado no painel ativo
          panels[selIdx].style.display = '';
        }
      });
    } catch(e) {}
  }

  fixTabPanels();
  var _t;
  try {
    new window.parent.MutationObserver(function() {
      clearTimeout(_t);
      _t = setTimeout(fixTabPanels, 120);
    }).observe(doc.body, { childList: true, subtree: true, attributes: true, attributeFilter: ['aria-selected', 'inert', 'hidden'] });
  } catch(e) {
    setInterval(fixTabPanels, 1000);
  }
})();
</script>
""", height=0)


# ══════════════════════════════════════════════════════════════════════════════
# REGEX PRÉ-COMPILADO (compila 1x no import, não 1x por produto)
# ══════════════════════════════════════════════════════════════════════════════
_RE_FALTA = re.compile(r"falt(?:a|ando|am|ou|aram|\.?)(?:\s+(?:de|do|da))?\s+(\d+)\s*(.*)")
_RE_FALTA_SHORT = re.compile(r"^f\.?\s+(\d+)\s*(.*)")
_RE_SOBRA = re.compile(r"(?:sobr(?:a|ando|am|ou|aram|\.?)|pass(?:a|ando|aram|ou|\.?))\s+(\d+)\s*(.*)")
_RE_SOBRA_SHORT = re.compile(r"^s\.?\s+(\d+)\s*(.*)")
_RE_FALTA_MID = re.compile(r"falt\w*\s+(?:de\s+)?(\d+)")
_RE_SOBRA_MID = re.compile(r"(?:sobr|pass)\w*\s+(\d+)")
_RE_ONLY_NUMBER = re.compile(r"^\d+([.,]\d+)?$")
_RE_COD_PROD = re.compile(r"^([A-Za-z]{0,2}\d+)\s*-\s*(.+)$")
_RE_SPACES = re.compile(r"\s+")
_RE_DIGITS = re.compile(r"\d+")
_RE_ALPHA = re.compile(r"[a-zA-Z]")
_RE_NON_ALNUM = re.compile(r"[^A-Z0-9]")
_RE_PA_SIZE = re.compile(
    r'\b\d+[\.,]?\d*\s*'
    r'(?:L|ML|KG|G|GR|SC|T|MG|WG|WP|SL|EC|CS|GD|OD|SE|FS|EW|ME|TG|WDG|ZC|DC|ULV)\b',
    re.IGNORECASE,
)


def _pacc(s: str) -> str:
    """Remove diacríticos: Ó→O, Ã→A, Ç→C, etc."""
    return ''.join(c for c in unicodedata.normalize('NFD', s) if unicodedata.category(c) != 'Mn')


def _pnorm(s: str) -> str:
    """Upper + strip + sem acentos."""
    return _pacc(s.strip().upper())


def _pstrip(s: str) -> str:
    """Remove sufixos de tamanho/formulação e espaços extras."""
    return re.sub(r'\s+', ' ', _RE_PA_SIZE.sub('', s)).strip()


# Palavras de apresentação que não identificam o produto ("… INJETAVEL FRASCO").
_RE_PA_GENERICAS = re.compile(
    r'\b(?:INJETAVEIS|INJETAVEL|FRASCOS?|POUR[\s-]*ON|SPOT[\s-]*ON|USO\s+TOPICO|TOPICO|ORAL)\b'
)


def _pcore(s: str) -> str:
    """Miolo do nome (já normalizado por _pnorm): sem tamanho e sem palavras de
    apresentação. Sem isso, "AMOX JA INJETAVEL FRASCO" e "DECTOMAX INJETAVEL
    FRASCO" ficavam 78% iguais só pelo sufixo e herdavam o P.A. um do outro."""
    return re.sub(r'\s+', ' ', _RE_PA_GENERICAS.sub('', _pstrip(s))).strip()


def _codigo_key(value) -> str:
    """Normaliza código de produto para comparações entre telas/tabelas."""
    if value is None:
        return ""
    s = str(value).strip()
    if not s or s.lower() == "nan":
        return ""
    if re.fullmatch(r"\d+\.0+", s):
        s = s.split(".", 1)[0]
    return s.upper()


def _build_pa_lookup(mapa: dict) -> tuple:
    """Constrói índices para busca multi-etapa de princípio ativo por nome de produto."""
    cat_n = {_pnorm(k): v for k, v in mapa.items()}
    cat_ns = {_pstrip(_pnorm(k)): v for k, v in mapa.items()}
    cat_n_keys = sorted(cat_n.keys(), key=len, reverse=True)
    cat_ns_keys = sorted(cat_ns.keys(), key=len, reverse=True)
    # miolo → P.A., para a sugestão comparar só o que identifica o produto
    cat_core = {}
    for k, v in mapa.items():
        c = _pcore(_pnorm(k))
        if c:
            cat_core[c] = v
    return mapa, cat_n, cat_ns, cat_n_keys, cat_ns_keys, cat_core


def _lookup_pa_from_index(nome: str, mapa: dict, cat_n: dict, cat_ns: dict,
                          cat_n_keys: list, cat_ns_keys: list,
                          cat_core: dict = None, permitir_fuzzy: bool = False) -> str:
    """Retorna o princípio ativo para um nome de produto usando match multi-etapa.

    Nome só PARECIDO não define o P.A. (PERITO não é SPERTO): sem casamento firme
    volta "" e o produto fica sem P.A. O palpite por semelhança é
    _sugerir_pa_por_semelhanca, só para o usuário confirmar. Não passe
    permitir_fuzzy=True para mostrar, buscar ou gravar P.A."""
    chave = nome.strip().upper()
    chave_n = _pnorm(chave)
    chave_s = _pstrip(chave_n)
    if chave in mapa:
        return mapa[chave]
    if chave_n in cat_n:
        return cat_n[chave_n]
    for ck in cat_n_keys:
        if ck in chave_n:
            return cat_n[ck]
    if chave_s in cat_ns:
        return cat_ns[chave_s]
    for ck in cat_ns_keys:
        if ck in chave_s:
            return cat_ns[ck]
    core = _pcore(chave_n)
    # "chave contém o nome" só vale se o nome tem miolo (não é só "INJETAVEL FRASCO")
    if len(chave_s) >= 5 and core:
        for ck in cat_n_keys:
            if chave_n in ck:
                return cat_n[ck]
        for ck in cat_ns_keys:
            if chave_s in ck:
                return cat_ns[ck]
    if not permitir_fuzzy:
        return ""
    if cat_core is not None:
        if not core:
            return ""
        m = _gcm(core, list(cat_core.keys()), n=1, cutoff=0.72)
        return cat_core[m[0]] if m else ""
    m = _gcm(chave_s, list(cat_ns.keys()), n=1, cutoff=0.72)
    if m:
        return cat_ns[m[0]]
    return ""


def _sugerir_pa_por_semelhanca(nome: str, idx: tuple) -> tuple:
    """Para produto SEM P.A.: (P.A., produto de origem) do cadastro de nome mais
    parecido (miolo, corte 0,72), ou ("", ""). É só sugestão: nunca grave nem
    mostre como o P.A. do produto. Mesma regra do PaMatcher.sugerir do camda-mcp
    e do app Principioativo."""
    mapa, cat_core = idx[0], idx[5]
    core = _pcore(_pnorm(str(nome)))
    if not core or _lookup_pa_from_index(str(nome), *idx):
        return "", ""
    m = _gcm(core, list(cat_core.keys()), n=1, cutoff=0.72)
    if not m:
        return "", ""
    # a última chave com esse miolo é a que está no cat_core
    origem = next(k for k in reversed(list(mapa)) if _pcore(_pnorm(k)) == m[0])
    return cat_core[m[0]], origem


# ══════════════════════════════════════════════════════════════════════════════
# BATCH SQL — escrita em lote (1 statement multi-linha em vez de 1 por linha).
# Crítico no Turso embedded replica: cada statement de escrita é um round-trip
# de rede ao primário, então executemany de N linhas custa N round-trips.
# ══════════════════════════════════════════════════════════════════════════════

_BATCH_MAX_PARAMS = 900  # abaixo do limite legado SQLITE_MAX_VARIABLE_NUMBER=999


def _chunks(seq, size):
    for i in range(0, len(seq), size):
        yield seq[i:i + size]


def _insert_many(conn, table: str, cols: list, rows: list) -> None:
    """INSERT multi-linha em chunks, substituindo executemany (1 round-trip/linha)."""
    if not rows:
        return
    ncols = len(cols)
    chunk_rows = max(1, _BATCH_MAX_PARAMS // ncols)
    col_sql = ", ".join(cols)
    row_ph = "(" + ", ".join("?" * ncols) + ")"
    for chunk in _chunks(rows, chunk_rows):
        ph = ", ".join(row_ph for _ in chunk)
        flat = [v for row in chunk for v in row]
        conn.execute(f"INSERT INTO {table} ({col_sql}) VALUES {ph}", flat)


_update_from_supported: bool | None = None


def _supports_update_from(conn) -> bool:
    """UPDATE ... FROM (VALUES ...) requer SQLite >= 3.33."""
    global _update_from_supported
    if _update_from_supported is None:
        try:
            ver = conn.execute("SELECT sqlite_version()").fetchone()[0]
            _update_from_supported = tuple(int(x) for x in ver.split(".")[:2]) >= (3, 33)
        except Exception:
            _update_from_supported = False
    return _update_from_supported


# ══════════════════════════════════════════════════════════════════════════════
# DATABASE — conexão + init de tabelas UMA VEZ SÓ
# ══════════════════════════════════════════════════════════════════════════════

# load_dotenv() e _get_secret() ficam no topo do arquivo, junto das senhas —
# a tela de login precisa deles antes deste ponto.
TURSO_DATABASE_URL = _get_secret("TURSO_DATABASE_URL")
TURSO_AUTH_TOKEN = _get_secret("TURSO_AUTH_TOKEN")
LOCAL_DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "camda_local.db")
_using_cloud = bool(TURSO_DATABASE_URL and TURSO_AUTH_TOKEN)


# ── Migração única: nível por balde → conteúdo restante da avaria ────────────
# Mesmo SQL do migrarConteudoAvarias do camda-mcp — quem rodar primeiro grava a
# marca (avarias_log, id_avaria 0, acao 'migracao_conteudo_v1') e o outro pula.
# Conta como medida a avaria com algum balde de nível >= 0 e != 50: 50% era o
# nível que o app/MCP inventavam ao criar o balde, então avaria só com baldes
# em 50% (ou "a medir", -1) fica "a medir". Soma os litros dos baldes medidos
# (nível % x capacidade_litros) e grava em L. avaria_unidades não é apagada.
_SQL_AV_MEDIDA = (
    "EXISTS (SELECT 1 FROM avaria_unidades u WHERE u.avaria_id = avarias.id "
    "AND u.nivel >= 0 AND u.nivel != 50)"
)
_SQL_AV_SOMA_L = (
    "ROUND((SELECT SUM(u.nivel / 100.0 * COALESCE(avarias.capacidade_litros, 20)) "
    "FROM avaria_unidades u WHERE u.avaria_id = avarias.id AND u.nivel >= 0), 1)"
)


def _migrar_conteudo_avarias(conn):
    feito = conn.execute(
        "SELECT 1 FROM avarias_log WHERE id_avaria = 0 AND acao = 'migracao_conteudo_v1'"
    ).fetchone()
    if feito:
        return
    quando = datetime.now(tz=_BRT).strftime("%Y-%m-%d %H:%M:%S")
    conn.execute(
        "INSERT INTO avarias_log (id_avaria, acao, antes, depois, quando, origem) "
        "SELECT id, 'conteudo_migrado', '', "
        f"json_object('conteudo_restante', {_SQL_AV_SOMA_L}, 'unidade_conteudo', 'L'), ?, 'app' "
        f"FROM avarias WHERE conteudo_restante IS NULL AND {_SQL_AV_MEDIDA}",
        (quando,),
    )
    conn.execute(
        f"UPDATE avarias SET conteudo_restante = {_SQL_AV_SOMA_L}, unidade_conteudo = 'L' "
        f"WHERE conteudo_restante IS NULL AND {_SQL_AV_MEDIDA}"
    )
    conn.execute(
        "INSERT INTO avarias_log (id_avaria, acao, antes, depois, quando, origem) "
        "VALUES (0, 'migracao_conteudo_v1', '', '', ?, 'app')",
        (quando,),
    )
    conn.commit()


def _init_schema(conn):
    """Cria tabelas, índices, triggers e roda as migrações.

    Cada statement daqui é uma ida ao Turso (DDL é escrita, não roda na réplica
    local). Por isso NÃO roda a cada conexão: `_get_connection` só chama quando
    a marca `schema_version` em `app_meta` difere da versão do código (ver
    `_schema_version`). Tudo aqui precisa continuar idempotente.
    """
    conn.execute("""
        CREATE TABLE IF NOT EXISTS app_meta (
            chave TEXT PRIMARY KEY,
            valor TEXT NOT NULL DEFAULT ''
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS estoque_mestre (
            codigo TEXT PRIMARY KEY,
            produto TEXT NOT NULL,
            categoria TEXT NOT NULL,
            qtd_sistema INTEGER NOT NULL DEFAULT 0,
            qtd_fisica INTEGER DEFAULT 0,
            diferenca INTEGER DEFAULT 0,
            nota TEXT DEFAULT '',
            status TEXT DEFAULT 'ok',
            ultima_contagem TEXT DEFAULT '',
            criado_em TEXT NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS historico_uploads (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            data TEXT NOT NULL,
            tipo TEXT NOT NULL,
            arquivo TEXT DEFAULT '',
            total_produtos_lote INTEGER DEFAULT 0,
            novos INTEGER DEFAULT 0,
            atualizados INTEGER DEFAULT 0,
            divergentes INTEGER DEFAULT 0
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS principios_ativos (
            produto TEXT NOT NULL,
            principio_ativo TEXT NOT NULL,
            categoria TEXT DEFAULT ''
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS reposicao_loja (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            codigo TEXT NOT NULL,
            produto TEXT NOT NULL,
            categoria TEXT NOT NULL,
            qtd_vendida INTEGER NOT NULL DEFAULT 0,
            criado_em TEXT NOT NULL,
            reposto INTEGER DEFAULT 0,
            reposto_em TEXT DEFAULT ''
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS vendas_historico (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            codigo TEXT NOT NULL,
            produto TEXT NOT NULL,
            grupo TEXT NOT NULL,
            qtd_vendida INTEGER NOT NULL DEFAULT 0,
            qtd_estoque INTEGER NOT NULL DEFAULT 0,
            data_upload TEXT NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS faturamento_gv (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            codigo TEXT NOT NULL,
            produto TEXT NOT NULL DEFAULT '',
            cooperado TEXT NOT NULL DEFAULT '',
            qtd_faturada INTEGER NOT NULL DEFAULT 0,
            data_ref TEXT NOT NULL,
            uploaded_em TEXT NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS pendencias_entrega (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            foto_base64 TEXT NOT NULL,
            data_registro TEXT NOT NULL,
            observacao TEXT DEFAULT ''
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS avarias (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            codigo TEXT NOT NULL,
            produto TEXT NOT NULL,
            qtd_avariada INTEGER NOT NULL DEFAULT 1,
            motivo TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'aberto',
            registrado_em TEXT NOT NULL,
            resolvido_em TEXT DEFAULT ''
        )
    """)
    # Migração: coluna capacidade_litros e tabela avaria_unidades
    try:
        conn.execute("ALTER TABLE avarias ADD COLUMN capacidade_litros REAL DEFAULT 20.0")
    except Exception:
        pass  # coluna já existe
    try:
        conn.execute("ALTER TABLE avarias ADD COLUMN foto_base64 TEXT DEFAULT ''")
    except Exception:
        pass  # coluna já existe
    conn.execute("""
        CREATE TABLE IF NOT EXISTS avaria_unidades (
            id        INTEGER PRIMARY KEY AUTOINCREMENT,
            avaria_id INTEGER NOT NULL,
            uid       TEXT    NOT NULL UNIQUE,
            nivel     REAL    NOT NULL DEFAULT 50.0
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS avaria_fotos (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            avaria_id     INTEGER NOT NULL,
            foto_base64   TEXT    NOT NULL,
            registrado_em TEXT    NOT NULL
        )
    """)
    # Observação da resolução e quem lançou (o MCP camda-mcp cria as mesmas colunas).
    for _col_av in ("obs_resolucao", "origem"):
        try:
            conn.execute(f"ALTER TABLE avarias ADD COLUMN {_col_av} TEXT DEFAULT ''")
        except Exception:
            pass  # coluna já existe
    # Histórico de cada avaria (mesmo DDL do DDL_AVARIAS_LOG do camda-mcp — mude os dois juntos).
    conn.execute("""
        CREATE TABLE IF NOT EXISTS avarias_log (
            id        INTEGER PRIMARY KEY AUTOINCREMENT,
            id_avaria INTEGER NOT NULL,
            acao      TEXT    NOT NULL,
            antes     TEXT    DEFAULT '',
            depois    TEXT    DEFAULT '',
            quando    TEXT    NOT NULL,
            origem    TEXT    NOT NULL DEFAULT ''
        )
    """)
    # Conteúdo restante da avaria (total nas embalagens avariadas, em L ou kg).
    # Substitui o nível por balde (avaria_unidades fica no banco, mas sem uso).
    try:
        conn.execute("ALTER TABLE avarias ADD COLUMN conteudo_restante REAL")
    except Exception:
        pass  # coluna já existe
    try:
        conn.execute("ALTER TABLE avarias ADD COLUMN unidade_conteudo TEXT DEFAULT ''")
    except Exception:
        pass  # coluna já existe
    try:
        _migrar_conteudo_avarias(conn)
    except Exception as _e_mig:
        try:
            conn.rollback()
        except Exception:
            pass
        print(f"[avarias] migração do conteúdo falhou: {_e_mig}")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS contagem_itens (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            upload_id INTEGER NOT NULL DEFAULT 0,
            codigo TEXT NOT NULL,
            produto TEXT NOT NULL,
            categoria TEXT NOT NULL,
            qtd_estoque INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'pendente',
            motivo TEXT DEFAULT '',
            qtd_divergencia INTEGER DEFAULT 0,
            registrado_em TEXT NOT NULL
        )
    """)
    # Vendas que entraram na lista de contagem antes de o TOTVS baixar o saldo
    # (ver _incluir_vendas_na_contagem): quando a baixa chega, popular_contagem
    # não reabre o item que já foi contado depois da venda.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS contagem_vendas_aguardando (
            codigo TEXT PRIMARY KEY,
            vendido INTEGER NOT NULL DEFAULT 0,
            registrado_em TEXT NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS validade_lotes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            filial TEXT DEFAULT '',
            grupo TEXT NOT NULL,
            produto TEXT NOT NULL,
            lote TEXT NOT NULL,
            fabricacao TEXT DEFAULT '',
            vencimento TEXT NOT NULL,
            quantidade INTEGER DEFAULT 0,
            valor REAL DEFAULT 0,
            uploaded_em TEXT NOT NULL
        )
    """)
    # Histórico de lotes (lotes_historico.py): cria e carrega a planilha atual.
    lotes_historico.criar_tabelas(conn)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS alertas_disparados (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tipo TEXT NOT NULL,
            ref_chave TEXT NOT NULL,
            data_disparo TEXT NOT NULL,
            UNIQUE(tipo, ref_chave)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS lancamentos_manuais (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            codigo TEXT NOT NULL,
            produto TEXT NOT NULL,
            categoria TEXT NOT NULL,
            tipo TEXT NOT NULL,
            quantidade INTEGER NOT NULL DEFAULT 1,
            motivo TEXT DEFAULT '',
            registrado_em TEXT NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS divergencias (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            codigo TEXT NOT NULL,
            produto TEXT NOT NULL,
            categoria TEXT NOT NULL,
            delta INTEGER NOT NULL,
            status TEXT NOT NULL,
            cooperado TEXT DEFAULT '',
            criado_em TEXT NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS historico_divergencias (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            codigo TEXT NOT NULL,
            produto TEXT NOT NULL,
            categoria TEXT NOT NULL,
            cooperado TEXT DEFAULT '',
            delta INTEGER NOT NULL,
            status TEXT NOT NULL,
            criado_em TEXT NOT NULL
        )
    """)
    # Alerta de "baixa parcial" (aba Divergências): grupos (cooperado + dia do
    # lançamento) que o usuário marcou como "ok, está certo assim".
    conn.execute("""
        CREATE TABLE IF NOT EXISTS baixas_parciais_dispensadas (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            cooperado TEXT NOT NULL,
            dia TEXT NOT NULL,
            dispensado_em TEXT NOT NULL,
            UNIQUE(cooperado, dia)
        )
    """)
    # Quando o app deu baixa (✅) numa divergência: historico_divergencias não
    # guarda a hora da baixa feita pelo app (o MCP grava a dele como acao='apagar').
    conn.execute("""
        CREATE TABLE IF NOT EXISTS divergencias_baixas (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            codigo TEXT NOT NULL,
            cooperado TEXT DEFAULT '',
            criado_em TEXT NOT NULL,
            baixado_em TEXT NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS fabricantes_produtos (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            fabricante TEXT NOT NULL,
            produto TEXT NOT NULL,
            UNIQUE(fabricante, produto)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS estocados_cooperados (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            produto TEXT NOT NULL,
            cooperado TEXT NOT NULL,
            quantidade INTEGER NOT NULL DEFAULT 0,
            data_entrada TEXT NOT NULL,
            observacao TEXT DEFAULT '',
            ativo INTEGER DEFAULT 1
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS materiais_terceiros (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            codigo_produto  TEXT    NOT NULL,
            descricao       TEXT    DEFAULT '',
            armazem         TEXT    DEFAULT '',
            grupo           TEXT    DEFAULT '',
            tipo            TEXT    DEFAULT '',
            codigo_parceiro TEXT    DEFAULT '',
            loja            TEXT    DEFAULT '',
            razao_social    TEXT    DEFAULT '',
            doc_origin      TEXT    NOT NULL,
            serie           TEXT    DEFAULT '',
            dt_emissao      TEXT    DEFAULT '',
            qtd_original    REAL    DEFAULT 0,
            qtd_entregue    REAL    DEFAULT 0,
            saldo           REAL    DEFAULT 0,
            total_nf        REAL    DEFAULT 0,
            total_devolvido REAL    DEFAULT 0,
            custo_prod      REAL    DEFAULT 0,
            tm              TEXT    DEFAULT '',
            data_lancto     TEXT    DEFAULT '',
            data_referencia TEXT    DEFAULT '',
            created_at      TEXT    DEFAULT ''
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS materiais_separacao (
            razao_social  TEXT PRIMARY KEY,
            separado      INTEGER DEFAULT 0,
            separado_em   TEXT    DEFAULT ''
        )
    """)
    # Separação por produto: permite marcar item a item o que já foi separado
    # para cada cooperado (materiais_separacao vira só o espelho "tudo pronto").
    conn.execute("""
        CREATE TABLE IF NOT EXISTS materiais_separacao_item (
            razao_social  TEXT    NOT NULL,
            produto       TEXT    NOT NULL,
            separado      INTEGER DEFAULT 0,
            separado_em   TEXT    DEFAULT '',
            PRIMARY KEY (razao_social, produto)
        )
    """)
    # Histórico de retiradas: diferenças detectadas entre dois relatórios
    # MATR480 consecutivos (saldo caiu ⇒ o cooperado retirou material).
    conn.execute("""
        CREATE TABLE IF NOT EXISTS retiradas_terceiros (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            data_movimento  TEXT    NOT NULL,
            cooperado       TEXT    NOT NULL,
            codigo_produto  TEXT    DEFAULT '',
            descricao       TEXT    DEFAULT '',
            grupo           TEXT    DEFAULT '',
            qtd_anterior    REAL    DEFAULT 0,
            qtd_atual       REAL    DEFAULT 0,
            qtd_retirada    REAL    DEFAULT 0,
            data_ref_anterior TEXT  DEFAULT '',
            registrado_em   TEXT    DEFAULT ''
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS mural_recados (
            id        INTEGER PRIMARY KEY AUTOINCREMENT,
            autor     TEXT    NOT NULL DEFAULT 'Anônimo',
            texto     TEXT    NOT NULL,
            tag       TEXT    NOT NULL DEFAULT 'aviso',
            cor       INTEGER NOT NULL DEFAULT 0,
            imagem    TEXT,
            arquivado INTEGER NOT NULL DEFAULT 0,
            criado_em TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now'))
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS inventario_ciclico (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            data_contagem   TEXT    NOT NULL,
            produto_id      TEXT    NOT NULL,
            produto_nome    TEXT    NOT NULL DEFAULT '',
            categoria_id    TEXT    NOT NULL DEFAULT '',
            categoria_label TEXT    NOT NULL DEFAULT '',
            categoria_cor   TEXT    NOT NULL DEFAULT '#A3A5AB',
            qtd_sistema     REAL    NOT NULL DEFAULT 0,
            qtd_contada     REAL,
            divergencia     REAL,
            score           REAL    NOT NULL DEFAULT 0,
            contado_em      TEXT    DEFAULT '',
            observacao      TEXT    DEFAULT '',
            UNIQUE(data_contagem, produto_id)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS variacao_estoque (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            codigo TEXT NOT NULL,
            produto TEXT NOT NULL,
            qtd_anterior INTEGER NOT NULL,
            qtd_atual INTEGER NOT NULL,
            delta INTEGER NOT NULL,
            detectado_em TEXT NOT NULL,
            upload_id INTEGER,
            status TEXT DEFAULT 'pendente',
            vendido_periodo INTEGER,
            entrada INTEGER
        )
    """)
    # Classificação veterinária dos medicamentos (classe terapêutica, espécie
    # alvo e segmento). Alimenta a dimensão CLASSE da aba 📉 Cobertura.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS classificacao_vet (
            codigo TEXT PRIMARY KEY,
            classe TEXT NOT NULL,
            especie TEXT DEFAULT '',
            segmento TEXT DEFAULT '',
            origem TEXT DEFAULT 'manual',
            confianca TEXT DEFAULT '',
            obs TEXT DEFAULT '',
            atualizado_em TEXT
        )
    """)
    conn.commit()

    # ── Índices para reduzir full-table scans ──
    _indices = [
        "CREATE INDEX IF NOT EXISTS idx_vh_codigo       ON vendas_historico(codigo)",
        "CREATE INDEX IF NOT EXISTS idx_vh_data         ON vendas_historico(data_upload)",
        "CREATE INDEX IF NOT EXISTS idx_vh_codigo_data  ON vendas_historico(codigo, data_upload)",
        "CREATE INDEX IF NOT EXISTS idx_div_codigo      ON divergencias(codigo)",
        "CREATE INDEX IF NOT EXISTS idx_div_criado      ON divergencias(criado_em)",
        "CREATE INDEX IF NOT EXISTS idx_vl_produto      ON validade_lotes(produto)",
        "CREATE INDEX IF NOT EXISTS idx_vl_vencimento   ON validade_lotes(vencimento)",
        "CREATE INDEX IF NOT EXISTS idx_reposto         ON reposicao_loja(reposto)",
        "CREATE INDEX IF NOT EXISTS idx_av_status       ON avarias(status)",
        "CREATE INDEX IF NOT EXISTS idx_avarias_log_id  ON avarias_log(id_avaria)",
        "CREATE INDEX IF NOT EXISTS idx_ci_codigo       ON contagem_itens(codigo)",
        "CREATE INDEX IF NOT EXISTS idx_mapa_pos_rua    ON mapa_posicoes(rua, face)",
        "CREATE INDEX IF NOT EXISTS idx_ret_ter_data    ON retiradas_terceiros(data_movimento)",
        "CREATE INDEX IF NOT EXISTS idx_ret_ter_coop    ON retiradas_terceiros(cooperado)",
        "CREATE INDEX IF NOT EXISTS idx_cvet_classe     ON classificacao_vet(classe)",
        # ── Auditoria de row reads (EXPLAIN QUERY PLAN) ──────────────────────
        # Só o que roda NO TURSO conta leitura: escritas, leituras dentro de
        # transação de escrita e tudo que o MCP (camda-mcp) consulta por HTTP.
        # variacao_estoque não tinha índice nenhum e cresce a cada upload.
        "CREATE INDEX IF NOT EXISTS idx_ve_detectado    ON variacao_estoque(detectado_em)",
        "CREATE INDEX IF NOT EXISTS idx_ve_status_det   ON variacao_estoque(status, detectado_em)",
        # DELETE ... WHERE data_disparo < ? (limpeza dos alertas)
        "CREATE INDEX IF NOT EXISTS idx_ad_data         ON alertas_disparados(data_disparo)",
        # DELETE/SELECT ... WHERE data_ref = ? (upload e conferência GV)
        "CREATE INDEX IF NOT EXISTS idx_fgv_data_ref    ON faturamento_gv(data_ref)",
        # DELETE ... WHERE data_referencia = ? (reimportar MATR480)
        "CREATE INDEX IF NOT EXISTS idx_mt_data_ref     ON materiais_terceiros(data_referencia)",
        # Históricos consultados por período pelo MCP
        "CREATE INDEX IF NOT EXISTS idx_hd_criado       ON historico_divergencias(criado_em)",
        "CREATE INDEX IF NOT EXISTS idx_lm_registrado   ON lancamentos_manuais(registrado_em)",
        "CREATE INDEX IF NOT EXISTS idx_ret_ter_reg     ON retiradas_terceiros(registrado_em)",
        # UPDATE/DELETE ... WHERE data_contagem=? AND produto_id=? a cada contagem
        "CREATE INDEX IF NOT EXISTS idx_cicli_prod_data ON inventario_cicli(produto_id, data_contagem)",
        # Subconsulta correlacionada de fotos por avaria (ver_avarias do MCP)
        "CREATE INDEX IF NOT EXISTS idx_af_avaria       ON avaria_fotos(avaria_id)",
        "CREATE INDEX IF NOT EXISTS idx_au_avaria       ON avaria_unidades(avaria_id)",
        "CREATE INDEX IF NOT EXISTS idx_pa_produto      ON principios_ativos(produto)",
        # Índices de EXPRESSÃO: o MCP filtra por UPPER(TRIM(codigo)), o que
        # anula os índices simples em codigo e varria a tabela inteira.
        "CREATE INDEX IF NOT EXISTS idx_vh_cod_norm     ON vendas_historico(UPPER(TRIM(codigo)), data_upload)",
        "CREATE INDEX IF NOT EXISTS idx_em_cod_norm     ON estoque_mestre(UPPER(TRIM(codigo)))",
        "CREATE INDEX IF NOT EXISTS idx_div_cod_norm    ON divergencias(UPPER(TRIM(codigo)))",
    ]
    for _idx_sql in _indices:
        try:
            conn.execute(_idx_sql)
        except Exception:
            pass
    conn.commit()

    # ── Triggers: sincroniza contagem_itens → inventario_cicli + status_ciclo ──
    # Dispara para qualquer cliente (Flutter, Streamlit) que altere o status.
    # O "sistema na contagem" é estoque_mestre.qtd_sistema de AGORA, não
    # contagem_itens.qtd_estoque: esse é o saldo de quando o item entrou na
    # lista e fica velho (upload Parcial Estoque e vendas não o atualizam),
    # enquanto qtd_fisica é gravado pelo app em cima do saldo atual. Misturar
    # os dois inventava sobras/faltas que ninguém contou. Os apps gravam
    # estoque_mestre ANTES de contagem_itens, então aqui já é o valor final.
    try:
        # Recria os triggers para garantir versão atualizada
        conn.execute("DROP TRIGGER IF EXISTS trig_contagem_to_cicli")
        conn.execute("DROP TRIGGER IF EXISTS trig_contagem_status_ciclo")
        conn.execute("""
            CREATE TRIGGER trig_contagem_to_cicli
            AFTER UPDATE OF status ON contagem_itens
            WHEN NEW.status IN ('certa', 'divergencia') AND OLD.status != NEW.status
            BEGIN
                INSERT OR REPLACE INTO inventario_cicli
                    (data_contagem, produto_id, produto_nome, categoria_id, categoria_label,
                     categoria_cor, qtd_sistema, qtd_contada, divergencia, contado_em, observacao)
                SELECT
                    date(datetime('now', '-3 hours')),
                    NEW.codigo,
                    COALESCE(em.produto, NEW.produto),
                    COALESCE(em.categoria, NEW.categoria),
                    COALESCE(em.categoria, NEW.categoria),
                    '#A3A5AB',
                    CAST(COALESCE(em.qtd_sistema, NEW.qtd_estoque) AS REAL),
                    CASE NEW.status
                        WHEN 'certa' THEN CAST(COALESCE(em.qtd_sistema, NEW.qtd_estoque) AS REAL)
                        ELSE CAST(COALESCE(em.qtd_fisica, em.qtd_sistema, NEW.qtd_estoque) AS REAL)
                    END,
                    CASE NEW.status
                        WHEN 'certa' THEN 0.0
                        ELSE CAST(COALESCE(em.qtd_fisica, em.qtd_sistema, NEW.qtd_estoque) AS REAL)
                             - CAST(COALESCE(em.qtd_sistema, NEW.qtd_estoque) AS REAL)
                    END,
                    datetime('now', '-3 hours'),
                    COALESCE(NEW.motivo, '')
                FROM estoque_mestre em
                WHERE em.codigo = NEW.codigo;
            END
        """)
        conn.execute("""
            CREATE TRIGGER trig_contagem_status_ciclo
            AFTER UPDATE OF status ON contagem_itens
            WHEN NEW.status IN ('certa', 'divergencia') AND OLD.status != NEW.status
            BEGIN
                UPDATE estoque_mestre
                SET status_ciclo = CASE NEW.status WHEN 'certa' THEN 'ok' ELSE 'divergencia' END,
                    qtd_contada_ciclo = CASE NEW.status
                        WHEN 'certa' THEN qtd_sistema
                        ELSE COALESCE(qtd_fisica, qtd_sistema)
                    END,
                    qtd_sistema_na_contagem = qtd_sistema,
                    contado_ciclo_em = datetime('now', '-3 hours')
                WHERE codigo = NEW.codigo;
            END
        """)
        # Trigger em estoque_mestre: captura divergências registradas diretamente
        # (ex: Flutter atualiza estoque_mestre sem passar por contagem_itens)
        conn.execute("DROP TRIGGER IF EXISTS trig_estoque_div_to_cicli")
        conn.execute("""
            CREATE TRIGGER trig_estoque_div_to_cicli
            AFTER UPDATE OF status ON estoque_mestre
            WHEN NEW.status IN ('falta', 'sobra') AND OLD.status NOT IN ('falta', 'sobra')
            BEGIN
                INSERT OR REPLACE INTO inventario_cicli
                    (data_contagem, produto_id, produto_nome, categoria_id, categoria_label,
                     categoria_cor, qtd_sistema, qtd_contada, divergencia, contado_em, observacao)
                VALUES (
                    date(datetime('now', '-3 hours')),
                    NEW.codigo,
                    NEW.produto,
                    NEW.categoria,
                    NEW.categoria,
                    '#A3A5AB',
                    CAST(NEW.qtd_sistema AS REAL),
                    CAST(COALESCE(NEW.qtd_fisica, NEW.qtd_sistema) AS REAL),
                    CAST(COALESCE(NEW.qtd_fisica, NEW.qtd_sistema) AS REAL) - CAST(NEW.qtd_sistema AS REAL),
                    datetime('now', '-3 hours'),
                    COALESCE(NEW.nota, '')
                );
            END
        """)
        conn.commit()
    except Exception:
        pass

    # ── Migração: coluna confirmado_em em contagem_itens para isolar dias ──
    try:
        conn.execute("ALTER TABLE contagem_itens ADD COLUMN confirmado_em TEXT DEFAULT ''")
        conn.commit()
    except Exception:
        pass

    # Trigger que seta confirmado_em ao confirmar item (Streamlit UI)
    try:
        conn.execute("DROP TRIGGER IF EXISTS trig_contagem_confirmado_em")
        conn.execute("""
            CREATE TRIGGER trig_contagem_confirmado_em
            AFTER UPDATE OF status ON contagem_itens
            WHEN NEW.status IN ('certa', 'divergencia') AND NEW.confirmado_em = ''
            BEGIN
                UPDATE contagem_itens
                SET confirmado_em = datetime('now', '-3 hours')
                WHERE id = NEW.id;
            END
        """)
        conn.commit()
    except Exception:
        pass

    # ── Migração: adiciona coluna imagem em mural_recados se ausente ──
    try:
        conn.execute("ALTER TABLE mural_recados ADD COLUMN imagem TEXT")
        conn.commit()
    except Exception:
        pass

    # ── Migração: adiciona coluna arquivado em mural_recados se ausente ──
    try:
        conn.execute("ALTER TABLE mural_recados ADD COLUMN arquivado INTEGER NOT NULL DEFAULT 0")
        conn.commit()
    except Exception:
        pass

    # ── Migração: remove UNIQUE antigo de materiais_terceiros se existir ──
    try:
        _mat_sql = (conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='materiais_terceiros'"
        ).fetchone() or ("",))[0]
        if "UNIQUE" in (_mat_sql or "").upper():
            conn.execute("""
                CREATE TABLE materiais_terceiros_new (
                    id              INTEGER PRIMARY KEY AUTOINCREMENT,
                    codigo_produto  TEXT NOT NULL,
                    descricao       TEXT DEFAULT '',
                    armazem         TEXT DEFAULT '',
                    tipo            TEXT DEFAULT '',
                    codigo_parceiro TEXT DEFAULT '',
                    loja            TEXT DEFAULT '',
                    razao_social    TEXT DEFAULT '',
                    doc_origin      TEXT NOT NULL,
                    serie           TEXT DEFAULT '',
                    dt_emissao      TEXT DEFAULT '',
                    qtd_original    REAL DEFAULT 0,
                    qtd_entregue    REAL DEFAULT 0,
                    saldo           REAL DEFAULT 0,
                    total_nf        REAL DEFAULT 0,
                    total_devolvido REAL DEFAULT 0,
                    custo_prod      REAL DEFAULT 0,
                    tm              TEXT DEFAULT '',
                    data_lancto     TEXT DEFAULT '',
                    data_referencia TEXT DEFAULT '',
                    created_at      TEXT DEFAULT ''
                )
            """)
            conn.execute("""
                INSERT OR IGNORE INTO materiais_terceiros_new
                SELECT id, codigo_produto, descricao, armazem, tipo,
                       codigo_parceiro, loja, razao_social, doc_origin, serie,
                       dt_emissao, qtd_original, qtd_entregue, saldo, total_nf,
                       total_devolvido, custo_prod, tm, data_lancto,
                       data_referencia, created_at
                FROM materiais_terceiros
            """)
            conn.execute("DROP TABLE materiais_terceiros")
            conn.execute("ALTER TABLE materiais_terceiros_new RENAME TO materiais_terceiros")
            conn.commit()
    except Exception:
        pass

    # ── Migração: separação por cooperado → separação por produto ──
    # Quem já estava marcado como separado passa a ter todos os seus produtos
    # marcados, para ninguém voltar para a fila por causa da migração.
    try:
        if not conn.execute(
            "SELECT COUNT(*) FROM materiais_separacao_item"
        ).fetchone()[0]:
            conn.execute("""
                INSERT OR IGNORE INTO materiais_separacao_item
                    (razao_social, produto, separado, separado_em)
                SELECT DISTINCT mt.razao_social, mt.descricao, 1,
                       COALESCE(ms.separado_em, '')
                FROM materiais_terceiros mt
                JOIN materiais_separacao ms ON ms.razao_social = mt.razao_social
                WHERE ms.separado = 1 AND COALESCE(mt.descricao, '') != ''
            """)
            conn.commit()
    except Exception:
        pass

    # ── Migração: adiciona coluna grupo em materiais_terceiros se ausente ──
    try:
        conn.execute("ALTER TABLE materiais_terceiros ADD COLUMN grupo TEXT DEFAULT ''")
        conn.commit()
    except Exception:
        pass

    # ── Migrações (roda 1x) ──
    try:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(reposicao_loja)").fetchall()}
        for col, definition in [
            ("qtd_vendida", "INTEGER NOT NULL DEFAULT 0"),
            ("reposto", "INTEGER DEFAULT 0"),
            ("reposto_em", "TEXT DEFAULT ''"),
        ]:
            if col not in cols:
                conn.execute(f"ALTER TABLE reposicao_loja ADD COLUMN {col} {definition}")
        conn.commit()
    except Exception:
        pass

    try:
        pend_cols = {row[1] for row in conn.execute("PRAGMA table_info(pendencias_entrega)").fetchall()}
        if "observacao" not in pend_cols:
            conn.execute("ALTER TABLE pendencias_entrega ADD COLUMN observacao TEXT DEFAULT ''")
        conn.commit()
    except Exception:
        pass

    # lancamentos_manuais no Turso foi criada sem "motivo" (o CREATE TABLE IF NOT
    # EXISTS não altera tabela que já existe), e o SELECT da aba 📥📤
    # Movimentações quebrava. Só adiciona a coluna — não apaga nada. Se houver
    # uma coluna com nome antigo, copia o texto dela para não perder o motivo.
    try:
        lanc_cols = {row[1] for row in conn.execute("PRAGMA table_info(lancamentos_manuais)").fetchall()}
        if lanc_cols and "motivo" not in lanc_cols:
            conn.execute("ALTER TABLE lancamentos_manuais ADD COLUMN motivo TEXT DEFAULT ''")
            for _antiga in ("observacao", "observacoes", "obs", "descricao"):
                if _antiga in lanc_cols:
                    conn.execute(
                        f"UPDATE lancamentos_manuais SET motivo = COALESCE({_antiga}, '') "
                        "WHERE COALESCE(motivo, '') = ''"
                    )
                    break
        conn.commit()
    except Exception:
        pass

    # Entrada corrigida pelas vendas do período (ver _SQL_ENTRADA). As linhas
    # antigas ficam com NULL e caem no delta > 0 de antes.
    try:
        ve_cols = {row[1] for row in conn.execute("PRAGMA table_info(variacao_estoque)").fetchall()}
        if ve_cols and "vendido_periodo" not in ve_cols:
            conn.execute("ALTER TABLE variacao_estoque ADD COLUMN vendido_periodo INTEGER")
        if ve_cols and "entrada" not in ve_cols:
            conn.execute("ALTER TABLE variacao_estoque ADD COLUMN entrada INTEGER")
        if ve_cols:
            # 05/12/2026: venda que ainda não tinha baixado o saldo do relatório
            # do TOTVS virou "entrada" falsa. Entrada só existe com delta > 0;
            # as linhas de saldo parado (delta 0) são só registro de venda.
            conn.execute(
                "UPDATE variacao_estoque SET entrada = 0, "
                "status = CASE WHEN delta = 0 THEN 'verificado' ELSE status END "
                "WHERE delta <= 0 AND entrada > 0"
            )
        conn.commit()
    except Exception:
        pass

    try:
        est_cols = {row[1] for row in conn.execute("PRAGMA table_info(estoque_mestre)").fetchall()}
        if "observacoes" not in est_cols:
            conn.execute("ALTER TABLE estoque_mestre ADD COLUMN observacoes TEXT DEFAULT ''")
        conn.commit()
    except Exception:
        pass

    try:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(estoque_mestre)").fetchall()}
        novas_cols_ciclo = [
            ("status_ciclo",              "TEXT DEFAULT ''"),
            ("qtd_contada_ciclo",         "INTEGER DEFAULT NULL"),
            ("qtd_sistema_na_contagem",   "INTEGER DEFAULT NULL"),
            ("contado_ciclo_em",          "TEXT DEFAULT ''"),
        ]
        for col, definition in novas_cols_ciclo:
            if col not in cols:
                conn.execute(f"ALTER TABLE estoque_mestre ADD COLUMN {col} {definition}")
        conn.commit()
    except Exception:
        pass

    # migração alertas_disparados já é criada no CREATE TABLE IF NOT EXISTS acima
    # mas garante que a constraint UNIQUE existe para DBs antigos sem ela
    try:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS alertas_disparados (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tipo TEXT NOT NULL,
                ref_chave TEXT NOT NULL,
                data_disparo TEXT NOT NULL,
                UNIQUE(tipo, ref_chave)
            )
        """)
        conn.commit()
    except Exception:
        pass

    # ── Tabelas do Mapa Visual ──
    try:
        ensure_mapa_tables(conn)
    except Exception:
        pass

    try:
        _migrar_mestre_zerados(conn)
    except Exception as _e_mig:
        try:
            conn.rollback()
        except Exception:
            pass
        print(f"[mestre] recarga dos zerados falhou: {_e_mig}")


def _migrar_mestre_zerados(conn) -> int:
    """Migração única (marca `mestre_zerados_v1` em app_meta): devolve ao
    estoque_mestre, com saldo 0, todo código que já saiu de lá mas aparece na
    contagem, nas divergências, nas vendas ou no mapa — antes os uploads
    apagavam o produto que zerava e ele sumia das buscas (ex.: Alion 5L
    227579/US227579). Daqui para frente os uploads zeram em vez de apagar
    (_zerar_no_mestre). Nome e categoria: contagem > divergência > venda > mapa;
    a categoria da venda (grupo do Protheus) perde para a de um código irmão
    que já está no mestre. Lê tudo antes, grava num INSERT OR IGNORE só."""
    if _meta_get(conn, "mestre_zerados_v1"):
        return 0
    conn.commit()  # leituras abaixo fora de transação de escrita (réplica local)
    K = _codigo_key
    mestre = conn.execute("SELECT codigo, produto, categoria FROM estoque_mestre").fetchall()
    no_mestre = {K(c) for c, _, _ in mestre}
    cat_por_nome = {_chave_nome_produto(p): cat for _, p, cat in mestre if cat}
    cand: dict = {}

    def _add(rows, cat_fraca=False):
        for cod, prod, cat in rows:
            ck = K(cod)
            if not ck or ck in no_mestre or _is_produto_ignorado(prod or ""):
                continue
            if not re.fullmatch(r"[A-Z]*\d+", ck):
                continue  # ex.: AUTO_US227579HERBICIDAALI, gravado por parser antigo na contagem
            e = cand.setdefault(ck, {"produto": "", "categoria": "", "fraca": True})
            if not e["produto"] and str(prod or "").strip():
                e["produto"] = str(prod).strip()
            cat = str(cat or "").strip()
            if cat and not e["categoria"]:  # fontes fortes vêm primeiro
                e["categoria"], e["fraca"] = cat, cat_fraca

    fontes = [
        ("SELECT UPPER(TRIM(codigo)), MAX(produto), MAX(categoria) FROM contagem_itens GROUP BY 1", False),
        ("SELECT UPPER(TRIM(codigo)), MAX(produto), MAX(categoria) FROM divergencias GROUP BY 1", False),
        ("SELECT UPPER(TRIM(codigo)), MAX(produto), MAX(grupo) FROM vendas_historico GROUP BY 1", True),
        ("SELECT UPPER(TRIM(m.codigo)), p.nome, '' FROM ("
         " SELECT codigo, produto_id FROM mapa_produtos WHERE codigo IS NOT NULL"
         " UNION SELECT codigo, produto_id FROM mapa_produtos_codigos) m"
         " JOIN mapa_produtos p ON p.produto_id = m.produto_id", True),
    ]
    for sql, fraca in fontes:
        try:
            _add(conn.execute(sql).fetchall(), fraca)
        except Exception:
            continue  # tabela ausente neste banco
    for e in cand.values():  # categoria forte de um candidato irmão (mesmo nome)
        if e["produto"] and e["categoria"] and not e["fraca"]:
            cat_por_nome.setdefault(_chave_nome_produto(e["produto"]), e["categoria"])
    agora = datetime.now(tz=_BRT).strftime("%Y-%m-%d %H:%M:%S")
    linhas = []
    for ck, e in sorted(cand.items()):
        if not e["produto"]:
            continue  # sem nome não dá para buscar nem juntar
        cat = e["categoria"]
        if e["fraca"]:
            cat = cat_por_nome.get(_chave_nome_produto(e["produto"])) or cat
        linhas.append((ck, e["produto"], cat or "OUTROS", agora, agora))
    if linhas:
        conn.executemany(
            "INSERT OR IGNORE INTO estoque_mestre "
            "(codigo, produto, categoria, qtd_sistema, qtd_fisica, diferenca, nota, status, ultima_contagem, criado_em) "
            "VALUES (?, ?, ?, 0, 0, 0, '', 'ok', ?, ?)",
            linhas,
        )
    _meta_set(conn, "mestre_zerados_v1", f"{agora} · {len(linhas)} códigos")
    conn.commit()
    return len(linhas)


def _sincronizar_divergencias_orfas(conn):
    """Divergências que só existem em estoque_mestre viram linha em `divergencias`.

    A busca roda na réplica local (não gasta leitura no Turso); só escreve
    quando acha alguma órfã.
    """
    try:
        agora_mig = datetime.now(tz=_BRT).strftime("%Y-%m-%d %H:%M:%S")
        orphans = conn.execute("""
            SELECT em.codigo, em.produto, em.categoria, em.diferenca, em.status,
                   COALESCE(NULLIF(TRIM(em.observacoes), ''), NULLIF(TRIM(em.nota), ''), '') AS cooperado
            FROM estoque_mestre em
            WHERE em.status IN ('falta', 'sobra')
              AND em.diferenca != 0
              AND NOT EXISTS (
                  SELECT 1 FROM divergencias d
                  WHERE UPPER(TRIM(d.codigo)) = UPPER(TRIM(em.codigo))
              )
        """).fetchall()
        for row in orphans:
            cod, prod, cat, diferenca, st_em, coop = row
            conn.execute(
                "INSERT INTO divergencias (codigo, produto, categoria, delta, status, cooperado, criado_em) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (cod, prod, cat, int(diferenca), st_em, coop, agora_mig),
            )
        if orphans:
            conn.commit()
    except Exception:
        pass


def _schema_version() -> str:
    """Versão do esquema = hash dos arquivos que contêm DDL.

    Qualquer deploy que mexa em app_turso.py / db_mapa.py / inventario_ciclico_tab.py
    muda o hash e faz o `_init_schema` rodar UMA vez; sem mudança de código, a
    conexão nova (a cada 30 min, a cada reconexão, a cada boot) não manda nenhum
    DDL para o Turso. Não há número de versão para lembrar de incrementar.
    """
    import hashlib
    h = hashlib.sha1()
    _base = os.path.dirname(os.path.abspath(__file__))
    for _nome in ("app_turso.py", "db_mapa.py", "inventario_ciclico_tab.py",
                  "lotes_historico.py"):
        try:
            with open(os.path.join(_base, _nome), "rb") as _f:
                h.update(_f.read())
        except Exception:
            h.update(_nome.encode())
    return h.hexdigest()[:16]


def _meta_get(conn, chave: str) -> str:
    """Lê uma marca de `app_meta` (réplica local). '' se não existe."""
    try:
        row = conn.execute("SELECT valor FROM app_meta WHERE chave = ?", (chave,)).fetchone()
        return str(row[0]) if row else ""
    except Exception:
        return ""


def _meta_set(conn, chave: str, valor: str) -> None:
    """Grava uma marca em `app_meta` (sem commit — quem chama faz)."""
    conn.execute(
        "INSERT INTO app_meta (chave, valor) VALUES (?, ?) "
        "ON CONFLICT(chave) DO UPDATE SET valor = excluded.valor",
        (chave, valor),
    )


def _replica_tem_dados(conn) -> bool:
    try:
        return bool(conn.execute("SELECT COUNT(*) FROM estoque_mestre").fetchone()[0])
    except Exception:
        return False


@st.cache_resource(ttl=1800)
def _get_connection():
    """Cria a conexão (renovada a cada 30 min).

    Tabelas/índices/migrações só rodam quando o código mudou desde a última vez
    (`_schema_version`): antes eram ~90 statements de DDL enviados ao Turso a
    cada conexão nova, incluindo DROP/CREATE de trigger, que ainda gerava frames
    para todas as réplicas sincronizarem.
    """
    if _using_cloud:
        conn = libsql.connect(
            LOCAL_DB_PATH,
            sync_url=TURSO_DATABASE_URL,
            auth_token=TURSO_AUTH_TOKEN,
        )
        try:
            conn.sync()
        except Exception as _e:
            if not _is_turso_blocked(_e):
                raise
            # Cota estourada: se a réplica local já tem dados, segue em modo
            # leitura com o último retrato; senão não há o que mostrar.
            if not _replica_tem_dados(conn):
                raise TursoBloqueado(str(_e)) from _e
            _turso_estado()["bloqueado"] = True
            logging.getLogger("camda").warning("Turso BLOCKED — usando réplica local: %s", _e)
            return conn
        _turso_estado()["bloqueado"] = False
    else:
        conn = libsql.connect(LOCAL_DB_PATH)

    _versao = _schema_version()
    if _meta_get(conn, "schema_version") != _versao:
        try:
            _init_schema(conn)
            _meta_set(conn, "schema_version", _versao)
            conn.commit()
            if _using_cloud:
                conn.sync()
        except Exception as _e:
            if not _is_turso_blocked(_e):
                raise
            try:
                conn.rollback()
            except Exception:
                pass
            if not _replica_tem_dados(conn):
                raise TursoBloqueado(str(_e)) from _e
            _turso_estado()["bloqueado"] = True
            return conn
    _sincronizar_divergencias_orfas(conn)
    return conn


def _force_reconnect():
    """Limpa cache e cria nova conexão Turso."""
    _get_connection.clear()
    st.session_state.pop("_synced", None)
    return _get_connection()


# ── Sync periódico da réplica ────────────────────────────────────────────────
# As leituras vêm da réplica LOCAL do libSQL. Antes ela só puxava do Turso uma
# vez por sessão, após escritas DESTE processo ou quando a conexão era renovada
# (30 min). Tudo que outro app grava (Contagemsimplificada, MCP camda-mcp, outra
# instância) ficava invisível até lá — e ainda atrás dos caches de 60 s/10 min.
# Agora a réplica sincroniza no máximo a cada _REPLICA_SYNC_S segundos e, se as
# divergências ou o ciclo mudaram, invalida os caches que mostram essas listas.
_REPLICA_SYNC_S = 15

_SQL_ASSINATURA_DIVERG = """
    SELECT
      (SELECT COUNT(*) || ':' || COALESCE(MAX(id), 0) || ':' || COALESCE(SUM(delta), 0)
              || ':' || COALESCE(SUM(LENGTH(cooperado)), 0) FROM divergencias),
      (SELECT COUNT(*) || ':' || COALESCE(MAX(contado_ciclo_em), '')
              || ':' || COALESCE(SUM(status_ciclo = 'ok'), 0)
              || ':' || COALESCE(SUM(status IN ('falta', 'sobra')), 0)
              || ':' || COALESCE(SUM(qtd_sistema), 0) FROM estoque_mestre)
"""


@st.cache_resource
def _replica_sync_state() -> dict:
    """Estado do sync periódico, compartilhado por todas as sessões do processo
    (variável de módulo não serve: o script é reexecutado a cada rerun)."""
    return {"ultimo": 0.0, "assinatura": None, "lock": threading.Lock()}


def _invalidar_caches_divergencia() -> None:
    """Limpa os caches que mostram divergências / status do mestre.

    Chame depois de QUALQUER escrita em `divergencias` ou nos campos de
    status/ciclo de `estoque_mestre`. Usa globals() porque get_db() pode rodar
    antes de as funções cacheadas serem definidas no script.
    """
    for _nome in ("get_divergencias", "get_historico_divergencias", "get_current_stock",
                  "get_baixas_parciais"):
        _fn = globals().get(_nome)
        if _fn is not None and hasattr(_fn, "clear"):
            try:
                _fn.clear()
            except Exception:
                pass


def _sync_replica_periodico(conn) -> None:
    est = _replica_sync_state()
    agora = time.monotonic()
    if agora - est["ultimo"] < _REPLICA_SYNC_S:
        return
    if not est["lock"].acquire(blocking=False):
        return  # outra sessão já está sincronizando
    try:
        est["ultimo"] = agora
        try:
            conn.sync()
        except Exception:
            return
        try:
            assinatura = tuple(conn.execute(_SQL_ASSINATURA_DIVERG).fetchone())
        except Exception:
            return
        if est["assinatura"] is not None and assinatura != est["assinatura"]:
            _invalidar_caches_divergencia()
        est["assinatura"] = assinatura
    finally:
        est["lock"].release()


def get_db():
    """Retorna conexão pronta, reconectando automaticamente se o stream expirou."""
    try:
        conn = _get_connection()
    except TursoBloqueado:
        _tela_turso_bloqueado()
        raise  # só chega aqui fora de uma execução do Streamlit
    if _using_cloud and _turso_estado()["bloqueado"]:
        # Sync e probe iriam ao Turso só para levar outro BLOCKED. A conexão é
        # recriada a cada 30 min e tenta de novo sozinha.
        return conn
    if _using_cloud:
        if not st.session_state.get("_synced"):
            try:
                conn.sync()
                st.session_state["_synced"] = True
            except Exception as _e:
                if "stream not found" in str(_e) or "404" in str(_e):
                    conn = _force_reconnect()
        else:
            _sync_replica_periodico(conn)
        # Probe rápido para detectar stream expirado
        try:
            conn.execute("SELECT 1").fetchone()
        except Exception as _e:
            if "stream not found" in str(_e) or "404" in str(_e):
                conn = _force_reconnect()
    return conn


def sync_db():
    """Sync com Turso (chamar UMA VEZ após todas as escritas)."""
    if _using_cloud:
        try:
            _get_connection().sync()
        except Exception as e:
            if _is_turso_blocked(e):
                _turso_estado()["bloqueado"] = True
            st.warning(f"⚠️ Sync falhou: {_msg_erro_banco(e)}")


# ══════════════════════════════════════════════════════════════════════════════
# LANÇAMENTOS MANUAIS — funções CRUD
# ══════════════════════════════════════════════════════════════════════════════

def inserir_lancamento(codigo: str, produto: str, categoria: str,
                       tipo: str, quantidade: int, motivo: str) -> bool:
    """Insere um lançamento manual e sincroniza. Retorna True se ok."""
    try:
        conn = get_db()
        agora = datetime.now(tz=_BRT).isoformat()
        conn.execute(
            """INSERT INTO lancamentos_manuais
               (codigo, produto, categoria, tipo, quantidade, motivo, registrado_em)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (codigo, produto, categoria, tipo, int(quantidade), motivo.strip(), agora),
        )
        conn.execute("COMMIT")
        sync_db()
        listar_lancamentos.clear()
        return True
    except Exception as e:
        st.error(f"❌ Erro ao salvar lançamento: {_msg_erro_banco(e)}")
        return False


@st.cache_data(ttl=60)
def listar_lancamentos(limit: int = 200) -> pd.DataFrame:
    """Retorna os últimos lançamentos manuais em ordem decrescente."""
    try:
        conn = get_db()
        rows = conn.execute(
            """SELECT id, codigo, produto, categoria, tipo, quantidade, motivo, registrado_em
               FROM lancamentos_manuais
               ORDER BY id DESC
               LIMIT ?""",
            (limit,),
        ).fetchall()
        cols = ["id", "codigo", "produto", "categoria", "tipo", "quantidade", "motivo", "registrado_em"]
        return pd.DataFrame(rows, columns=cols) if rows else pd.DataFrame(columns=cols)
    except Exception as _e_db:
        _avisar_erro_banco('lançamentos manuais', _e_db)
        return pd.DataFrame(columns=["id", "codigo", "produto", "categoria", "tipo", "quantidade", "motivo", "registrado_em"])


def excluir_lancamento(lancamento_id: int) -> bool:
    """Remove um lançamento manual pelo id."""
    try:
        conn = get_db()
        conn.execute("DELETE FROM lancamentos_manuais WHERE id = ?", (lancamento_id,))
        conn.execute("COMMIT")
        sync_db()
        listar_lancamentos.clear()
        return True
    except Exception as e:
        st.error(f"❌ Erro ao excluir lançamento: {_msg_erro_banco(e)}")
        return False


# ══════════════════════════════════════════════════════════════════════════════
# PENDÊNCIAS DE ENTREGA — funções CRUD
# ══════════════════════════════════════════════════════════════════════════════

def inserir_pendencia(foto_bytes: bytes, observacao: str = ""):
    img = Image.open(io.BytesIO(foto_bytes)).convert("RGB")
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=70, optimize=True)
    foto_b64 = base64.b64encode(buf.getvalue()).decode("utf-8")
    data_hoje = datetime.now(tz=_BRT).date().isoformat()
    conn = get_db()
    conn.execute(
        "INSERT INTO pendencias_entrega (foto_base64, data_registro, observacao) VALUES (?, ?, ?)",
        (foto_b64, data_hoje, observacao.strip())
    )
    conn.commit()
    sync_db()
    listar_pendencias.clear()
    listar_pendencias_meta.clear()


@st.cache_data(ttl=60)
def listar_pendencias_meta() -> list:
    """Versão leve (sem foto_base64) para o banner de alertas que roda a cada rerun."""
    try:
        return get_db().execute(
            "SELECT id, data_registro FROM pendencias_entrega ORDER BY data_registro DESC"
        ).fetchall()
    except Exception as _e_db:
        _avisar_erro_banco('pendências de entrega', _e_db)
        return []


@st.cache_data(ttl=60)
def listar_pendencias() -> list:
    try:
        rows = get_db().execute(
            "SELECT id, foto_base64, data_registro, observacao FROM pendencias_entrega ORDER BY data_registro DESC"
        ).fetchall()
        return rows
    except Exception as _e_db:
        _avisar_erro_banco('pendências de entrega', _e_db)
        return []


def deletar_pendencia(pid: int):
    conn = get_db()
    conn.execute("DELETE FROM pendencias_entrega WHERE id = ?", (pid,))
    conn.commit()
    sync_db()
    listar_pendencias.clear()
    listar_pendencias_meta.clear()


def _dias_desde(data_str: str) -> int:
    try:
        return (datetime.now(tz=_BRT).date() - date.fromisoformat(data_str)).days
    except Exception:
        return 0


# Tolerância (unidades) entre saída detectada e venda registrada — cobre
# arredondamento e pequenas diferenças de corte entre os dois relatórios.
_TOL_SAIDA_VENDA = 1

# Entrada de uma linha de variacao_estoque: só quando o saldo SUBIU (delta > 0);
# aí vale saldo novo − anterior + vendas do período (coluna `entrada`, gravada
# por detectar_e_registrar_variacoes). Saldo parado ou em queda nunca é entrada:
# o saldo do relatório do TOTVS nem sempre já baixou a venda do mesmo período, e
# "delta + vendido" com delta ≤ 0 inventava entradas. (Armazenado de cooperado é
# a loja 70, sistema à parte: nunca entra neste estoque.)
# Linhas antigas, sem a coluna, caem no delta. Espelho: sqlEntrada (camda-mcp).
_SQL_ENTRADA = "(CASE WHEN delta > 0 THEN COALESCE(entrada, delta) ELSE 0 END)"


@st.cache_data(ttl=60)
def checar_saidas_sem_venda(apenas_pendentes: bool = True) -> list:
    """Saídas de estoque (delta < 0 em variacao_estoque) NÃO explicadas por
    venda registrada no período — candidatas a transferência entre unidades.

    JANELA DE MATCH (validada nos dados reais em 07/2026): detectado_em é
    timestamp completo do upload de estoque ("YYYY-MM-DD HH:MM:SS"), enquanto
    vendas_historico.data_upload é só a data de REFERÊNCIA do relatório
    ("YYYY-MM-DD") e normalmente fica um dia ATRÁS da detecção — a venda de
    08/07 explica a queda detectada no upload de estoque de 09/07 de manhã.
    Match por dia igual falharia silenciosamente (0 vendas encontradas para
    quedas 100% explicadas).

    O delta cobre TODA a movimentação desde o upload de estoque ANTERIOR, não
    só a do dia anterior: na segunda-feira o upload compara com o de sábado, e
    a queda é explicada pelas vendas de sábado (data de referência 2 dias
    atrás). Janela fixa de 1 dia marcava todas as vendas do fim de semana como
    "possível transferência". Por isso a janela vai do dia do upload anterior
    (historico_uploads) até o dia da detecção — nunca mais estreita que
    [dia da detecção - 1 dia, dia da detecção], a janela original validada.

    Deltas do mesmo código no mesmo dia são SOMADOS antes da comparação —
    comparar linha a linha deixaria a mesma venda "explicar" duas quedas
    (caso real: NONGRASS -38 e -31 no mesmo dia com 69 vendidos).

    Retorna um dict por grupo (codigo, dia) suspeito: codigo, produto, dia,
    saida_total (>0), vendido, linhas=[{id, qtd_anterior, qtd_atual, delta,
    detectado_em, status}, ...].
    """
    conn = get_db()
    try:
        sql = (
            "SELECT id, codigo, produto, qtd_anterior, qtd_atual, delta, detectado_em, status "
            "FROM variacao_estoque WHERE delta < 0"
        )
        if apenas_pendentes:
            sql += " AND status = 'pendente'"
        sql += " ORDER BY detectado_em DESC LIMIT 1000"
        saidas = conn.execute(sql).fetchall()
    except Exception as _e_db:
        _avisar_erro_banco('saídas sem venda', _e_db)
        return []
    if not saidas:
        return []

    dias = {str(r[6])[:10] for r in saidas}
    try:
        datas_uploads = {
            str(r[0])[:10]
            for r in conn.execute(
                "SELECT DISTINCT substr(data, 1, 10) FROM historico_uploads"
            ).fetchall()
        }
    except Exception as _e_db:
        _avisar_erro_banco('datas de upload (saídas sem venda)', _e_db)
        datas_uploads = set()
    inicio_janela: dict = {}
    for dia in dias:
        try:
            vespera = (date.fromisoformat(dia) - timedelta(days=1)).isoformat()
        except Exception:
            continue
        upload_anterior = max((d for d in datas_uploads if d < dia), default=None)
        inicio_janela[dia] = min(upload_anterior, vespera) if upload_anterior else vespera
    if not inicio_janela:
        return []
    corte = min(inicio_janela.values())
    vendas: dict = {}  # _codigo_key -> {dia_venda: qtd}
    try:
        for cod_v, dia_v, qtd_v in conn.execute(
            "SELECT codigo, data_upload, SUM(qtd_vendida) FROM vendas_historico "
            "WHERE data_upload >= ? GROUP BY codigo, data_upload",
            (corte,),
        ).fetchall():
            por_dia = vendas.setdefault(_codigo_key(cod_v), {})
            dv = str(dia_v)[:10]
            por_dia[dv] = por_dia.get(dv, 0) + int(qtd_v or 0)
    except Exception as _e_db:
        _avisar_erro_banco('saídas sem venda', _e_db)
        return []

    grupos: dict = {}
    for vid, cod, prod, q_ant, q_atu, delta, det_em, status in saidas:
        dia = str(det_em)[:10]
        g = grupos.setdefault((_codigo_key(cod), dia), {
            "codigo": cod, "produto": prod, "dia": dia,
            "saida_total": 0, "linhas": [],
        })
        g["saida_total"] += abs(int(delta))
        g["linhas"].append({
            "id": vid, "qtd_anterior": q_ant, "qtd_atual": q_atu,
            "delta": int(delta), "detectado_em": det_em, "status": status,
        })

    suspeitos = []
    for (cod_key, dia), g in grupos.items():
        ini = inicio_janela.get(dia)
        if ini is None:
            continue
        vendido = sum(
            q for dv, q in vendas.get(cod_key, {}).items() if ini <= dv <= dia
        )
        if g["saida_total"] > vendido + _TOL_SAIDA_VENDA:
            g["vendido"] = vendido
            suspeitos.append(g)
    suspeitos.sort(key=lambda g: (g["dia"], str(g["produto"])), reverse=True)
    return suspeitos


_MOTIVO_TRANSF = "🔄 Saída sem venda (possível transferência)"
_MOTIVO_ENTRADA = "📥 Entrada de estoque (produto novo/recebido)"
# Janela (em dias) das entradas que entram na lista de contagem: cobre o dia
# atual e o(s) anterior(es), sem trazer variações antigas de volta.
_DIAS_ENTRADA_CONTAGEM = 2


def _incluir_entradas_na_contagem(entradas: list, conn) -> None:
    """Coloca os produtos que ENTRARAM no estoque (_SQL_ENTRADA > 0 em
    variacao_estoque: compra/recebimento/produto novo) na lista de contagem
    (contagem_itens), para conferir fisicamente o que chegou.

    Espelha _incluir_saidas_na_contagem: mesmo upsert de popular_contagem —
    se o código já está na lista volta para 'pendente'; senão insere.

    entradas: lista de dicts com codigo, produto, qtd_atual, delta.
    """
    now = datetime.now(tz=_BRT).strftime("%Y-%m-%d %H:%M:%S")
    for e in entradas:
        codigo = e["codigo"]
        qtd_atual = int(e["qtd_atual"])
        delta = int(e["delta"])
        motivo = f"{_MOTIVO_ENTRADA} +{delta} un"
        row = conn.execute(
            "SELECT categoria FROM estoque_mestre WHERE codigo = ?", (codigo,)
        ).fetchone()
        categoria = row[0] if row else "OUTROS"
        existe = conn.execute(
            "SELECT id FROM contagem_itens WHERE codigo = ?", (codigo,)
        ).fetchone()
        if existe:
            conn.execute(
                "UPDATE contagem_itens SET status='pendente', motivo=?, "
                "qtd_estoque=?, qtd_divergencia=0, registrado_em=? WHERE id=?",
                (motivo, qtd_atual, now, existe[0]),
            )
        else:
            conn.execute(
                "INSERT INTO contagem_itens (upload_id, codigo, produto, categoria, "
                "qtd_estoque, status, motivo, qtd_divergencia, registrado_em) "
                "VALUES (0, ?, ?, ?, ?, 'pendente', ?, 0, ?)",
                (codigo, e["produto"], categoria, qtd_atual, motivo, now),
            )
    _invalidar_cache_contagem()


_MOTIVO_VENDA = "🛒 Vendeu"


def _quedas_sem_venda_do_dia(conn, codigos, data_ref: str) -> dict:
    """Queda de saldo do dia que as vendas ainda não explicam, por código.

    O TOTVS às vezes baixa o saldo ANTES de a venda aparecer no relatório de
    vendas (METSURAM 10/12: 625→623 às 15:31 sem venda; os 2 vendidos só
    apareceram às 17:31, com o saldo já parado), ou a baixa vem num upload de
    ESTOQUE no meio (VANTACOR 09/12: 184→4 no manual das 09:24; os 100
    vendidos apareceram às 10:31). Nos dois casos a venda com saldo parado já
    está baixada. Conta: soma das quedas do dia − vendas lançadas em linhas sem
    alta (delta ≤ 0) do dia. Venda que entrou numa linha de entrada (delta > 0)
    já foi explicada pela entrada. SÓ leitura: chame antes da 1ª escrita.
    """
    cods = [c for c in dict.fromkeys(codigos or []) if c]
    if not cods or not data_ref:
        return {}
    out: dict = {}
    try:
        for chunk in _chunks(cods, 400):
            ph = ",".join("?" * len(chunk))
            for cod, queda, vend in conn.execute(
                f"SELECT codigo, "
                f"SUM(CASE WHEN delta < 0 THEN -delta ELSE 0 END), "
                f"SUM(CASE WHEN delta <= 0 THEN COALESCE(vendido_periodo, 0) ELSE 0 END) "
                f"FROM variacao_estoque WHERE detectado_em >= ? AND codigo IN ({ph}) "
                f"GROUP BY codigo", [data_ref, *chunk]
            ).fetchall():
                sobra = int(float(queda or 0)) - int(float(vend or 0))
                if sobra > 0:
                    out[cod] = sobra
    except Exception:
        return {}
    return out


def _incluir_vendas_na_contagem(records: list, vendas_periodo: dict,
                                estado_atual: dict, conn, now: str,
                                ja_baixado: dict = None) -> int:
    """Põe na lista de contagem, na hora, o produto que VENDEU mas cujo saldo o
    TOTVS ainda não baixou (saldo igual ao do upload anterior). É o mesmo
    upload que manda o "🛒 Vendeu" no Telegram, então o aviso chega e o item
    já está pendente nos apps de contagem.

    Quem tem saldo diferente já foi reaberto por popular_contagem. A venda fica
    em contagem_vendas_aguardando: quando o saldo do TOTVS cair (baixa
    atrasada), popular_contagem não reabre o item contado depois da venda.
    ja_baixado: codigo -> queda do dia ainda sem venda (_quedas_sem_venda_do_dia).
    A venda abate dela primeiro: o que ela cobre o TOTVS já baixou.
    Devolve quantos itens entraram/voltaram para a lista.
    """
    if not vendas_periodo:
        return 0
    alvos = []
    for r in records:
        cod = r["codigo"]
        vend = int(vendas_periodo.get(_codigo_key(cod), 0) or 0)
        if vend <= 0 or cod not in (estado_atual or {}):
            continue
        try:
            parado = int(estado_atual.get(cod) or 0) == int(r["qtd_sistema"] or 0)
        except (TypeError, ValueError):
            parado = False
        if parado:
            vend -= min(vend, int((ja_baixado or {}).get(cod, 0) or 0))
            if vend > 0:
                alvos.append((r, vend))
    if not alvos:
        return 0

    for r, vend in alvos:
        cod = r["codigo"]
        try:
            qtd_txt = _bp_fmt_qtd(r.get("produto", ""), vend)
        except Exception:
            qtd_txt = f"{vend} un."
        motivo = f"{_MOTIVO_VENDA} {qtd_txt} · TOTVS ainda não baixou o saldo"
        qtd = int(r["qtd_sistema"] or 0)
        existe = conn.execute(
            "SELECT id FROM contagem_itens WHERE codigo = ?", (cod,)
        ).fetchone()
        if existe:
            conn.execute(
                "UPDATE contagem_itens SET status='pendente', motivo=?, "
                "qtd_estoque=?, qtd_divergencia=0, registrado_em=? WHERE codigo=?",
                (motivo, qtd, now, cod),
            )
        else:
            conn.execute(
                "INSERT INTO contagem_itens (upload_id, codigo, produto, categoria, "
                "qtd_estoque, status, motivo, qtd_divergencia, registrado_em) "
                "VALUES (0, ?, ?, ?, ?, 'pendente', ?, 0, ?)",
                (cod, r.get("produto", ""), r.get("categoria", "") or "OUTROS",
                 qtd, motivo, now),
            )
        conn.execute(
            "INSERT INTO contagem_vendas_aguardando (codigo, vendido, registrado_em) "
            "VALUES (?, ?, ?) ON CONFLICT(codigo) DO UPDATE SET "
            "vendido = contagem_vendas_aguardando.vendido + excluded.vendido, "
            "registrado_em = excluded.registrado_em",
            (cod, vend, now),
        )
    _invalidar_cache_contagem()
    return len(alvos)


def _incluir_saidas_na_contagem(grupos: list, conn) -> None:
    """Coloca os produtos com saída sem venda na lista de contagem
    (contagem_itens) para a conferência física confirmar se foi
    transferência ou falta. Mesmo upsert de popular_contagem: se o código
    já está na lista volta para 'pendente'; senão insere."""
    now = datetime.now(tz=_BRT).strftime("%Y-%m-%d %H:%M:%S")
    for g in grupos:
        codigo = g["codigo"]
        # linhas vêm ordenadas por detectado_em DESC — [0] é o estado mais recente
        qtd_atual = int(g["linhas"][0]["qtd_atual"])
        row = conn.execute(
            "SELECT categoria FROM estoque_mestre WHERE codigo = ?", (codigo,)
        ).fetchone()
        # Saída total tira o produto do mestre, então o SELECT acima não acha
        # nada justamente nos casos mais interessantes: cai na classificação
        # pelo nome em vez de jogar tudo em OUTROS.
        categoria = row[0] if row else classify_product(g["produto"] or "")
        existe = conn.execute(
            "SELECT id FROM contagem_itens WHERE codigo = ?", (codigo,)
        ).fetchone()
        if existe:
            conn.execute(
                "UPDATE contagem_itens SET status='pendente', motivo=?, "
                "qtd_estoque=?, qtd_divergencia=0, registrado_em=? WHERE id=?",
                (_MOTIVO_TRANSF, qtd_atual, now, existe[0]),
            )
        else:
            conn.execute(
                "INSERT INTO contagem_itens (upload_id, codigo, produto, categoria, "
                "qtd_estoque, status, motivo, qtd_divergencia, registrado_em) "
                "VALUES (0, ?, ?, ?, ?, 'pendente', ?, 0, ?)",
                (codigo, g["produto"], categoria, qtd_atual, _MOTIVO_TRANSF, now),
            )
    _invalidar_cache_contagem()


@st.cache_resource
def _alertas_registro_estado() -> dict:
    """Dia em que os alertas foram registrados pela última vez neste processo."""
    return {"dia": "", "lock": threading.Lock()}


def _registrar_alertas_1x_dia(forcar: bool = False) -> bool:
    """Roda `_registrar_alertas_no_banco` no máximo UMA vez por dia.

    Antes rodava 1x por sessão do navegador — cada aba aberta, cada F5 e cada
    reconexão do celular repetia o registro inteiro. Agora o dia fica marcado em
    dois lugares: na memória do processo e em `app_meta` (para valer também
    depois de o Streamlit Cloud reiniciar o app). `forcar=True` é para depois de
    um upload, quando há dado novo para avaliar.

    Devolve True se registrou (quem chama invalida o cache de leitura).
    """
    hoje_iso = datetime.now(tz=_BRT).date().isoformat()
    est = _alertas_registro_estado()
    if not forcar and est["dia"] == hoje_iso:
        return False
    if _turso_estado()["bloqueado"]:
        return False  # não dá para gravar; os alertas já gravados continuam aparecendo
    if not est["lock"].acquire(blocking=False):
        return False  # outra sessão já está registrando
    try:
        if not forcar and _meta_get(get_db(), "alertas_registrados_em") == hoje_iso:
            est["dia"] = hoje_iso
            return False
        _registrar_alertas_no_banco()
        est["dia"] = hoje_iso
        return True
    finally:
        est["lock"].release()


def _registrar_alertas_no_banco():
    """Verifica condições de alerta e registra no banco (side-effect only).

    Chamada só por `_registrar_alertas_1x_dia`. Faz TODAS as leituras primeiro
    (réplica local, de graça) e só então escreve, num lote: depois do primeiro
    INSERT a conexão entra em transação de escrita e qualquer SELECT seguinte
    passa a rodar no Turso — era o que fazia cada alerta custar uma ida ao banco
    e as buscas em variacao_estoque virarem full scan remoto.
    """
    hoje = datetime.now(tz=_BRT).date()
    hoje_iso = hoje.isoformat()
    conn = get_db()

    # ── 1. Leituras (nenhuma escrita antes daqui) ────────────────────────────
    try:
        ja_disparados = {
            (str(t), str(k)): str(d)
            for t, k, d in conn.execute(
                "SELECT tipo, ref_chave, data_disparo FROM alertas_disparados"
            ).fetchall()
        }
    except Exception:
        ja_disparados = {}

    novos: list = []      # [(tipo, ref_chave)]
    vistos: set = set()

    def _novo(tipo: str, chave: str) -> bool:
        """Enfileira o alerta se ainda não foi disparado. True = é novo."""
        k = (tipo, chave)
        if k in ja_disparados or k in vistos:
            return False
        vistos.add(k)
        novos.append(k)
        return True

    try:
        for produto, lote, venc_str in conn.execute(
            "SELECT produto, lote, vencimento FROM validade_lotes "
            "WHERE vencimento >= ? AND vencimento <= ?",
            (hoje_iso, (hoje + timedelta(days=30)).isoformat() + "~"),
        ).fetchall():
            try:
                venc = date.fromisoformat(str(venc_str)[:10])
                if 0 <= (venc - hoje).days <= 30:
                    _novo("validade_30d", f"{produto}|{lote}")
            except Exception:
                continue
    except Exception:
        pass

    try:
        for pid, data_reg in listar_pendencias_meta():
            if _dias_desde(data_reg) > 5:
                _novo("pendencia_5d", str(pid))
    except Exception:
        pass

    try:
        for item in checar_reconciliacao_gv():
            _novo("reconciliacao_gv", f"{item['cooperado']}|{item['data_ref']}")
    except Exception:
        pass

    try:
        for codigo, produto, delta, detectado_em in conn.execute(
            f"SELECT codigo, produto, {_SQL_ENTRADA}, detectado_em FROM variacao_estoque "
            f"WHERE {_SQL_ENTRADA} > 0 AND status = 'pendente'"
        ).fetchall():
            _novo("aumento_estoque", f"{codigo}|{str(detectado_em)[:10]}")
    except Exception:
        pass

    # ── Entradas de estoque (compra/recebimento/produto novo) → Contagem ─────
    # Marcador próprio (tipo 'contagem_entrada'), separado do alerta
    # 'aumento_estoque': assim a inclusão na contagem não depende de o alerta
    # ainda não ter sido disparado, e entradas detectadas ONTEM continuam
    # entrando na contagem de hoje. A janela de _DIAS_ENTRADA_CONTAGEM dias
    # evita que variações antigas ainda 'pendente' inundem a lista.
    novas_entradas: dict = {}
    try:
        corte_ent = (hoje - timedelta(days=_DIAS_ENTRADA_CONTAGEM)).isoformat()
        # Um mesmo código pode ter várias entradas na janela (uploads
        # diferentes): acumula o delta e guarda o qtd_atual mais recente.
        for codigo, produto, delta, detectado_em, qtd_atual in conn.execute(
            f"SELECT codigo, produto, {_SQL_ENTRADA}, detectado_em, qtd_atual FROM variacao_estoque "
            f"WHERE {_SQL_ENTRADA} > 0 AND detectado_em >= ? ORDER BY detectado_em ASC",
            (corte_ent,),
        ).fetchall():
            chave = f"{codigo}|{str(detectado_em)[:10]}"
            # A mesma chave pode vir em mais de uma linha (dois uploads no dia):
            # todas somam no delta, mas o marcador é gravado uma vez só.
            if ("contagem_entrada", chave) in ja_disparados:
                continue
            _novo("contagem_entrada", chave)
            ent = novas_entradas.setdefault(codigo, {
                "codigo": codigo, "produto": produto,
                "qtd_atual": qtd_atual, "delta": 0,
            })
            ent["produto"] = produto
            ent["qtd_atual"] = qtd_atual  # ASC ⇒ o último visto é o mais recente
            ent["delta"] += int(delta)
    except Exception:
        novas_entradas = {}

    novos_transf: list = []
    try:
        for g in checar_saidas_sem_venda():
            if _novo("transferencia_saida", f"{g['codigo']}|{g['dia']}"):
                novos_transf.append(g)
    except Exception:
        novos_transf = []

    cutoff = (hoje - timedelta(days=5)).isoformat()
    ha_antigos = any(d < cutoff for d in ja_disparados.values())

    # ── 2. Escritas, num lote só ─────────────────────────────────────────────
    try:
        for chunk in _chunks(novos, 200):
            ph = ", ".join("(?, ?, ?)" for _ in chunk)
            flat = [v for (tipo, chave) in chunk for v in (tipo, chave, hoje_iso)]
            conn.execute(
                "INSERT OR IGNORE INTO alertas_disparados (tipo, ref_chave, data_disparo) "
                f"VALUES {ph}",
                flat,
            )
        if novas_entradas:
            _incluir_entradas_na_contagem(list(novas_entradas.values()), conn)
        # Primeira detecção também coloca o produto na lista de contagem —
        # a conferência física decide se foi transferência ou falta.
        if novos_transf:
            _incluir_saidas_na_contagem(novos_transf, conn)
        if ha_antigos:
            conn.execute("DELETE FROM alertas_disparados WHERE data_disparo < ?", (cutoff,))
        _meta_set(conn, "alertas_registrados_em", hoje_iso)
        conn.commit()
        sync_db()
    except Exception as _e:
        logging.getLogger("camda").warning("registro de alertas falhou: %s", _e)
        try:
            conn.rollback()  # não deixa a conexão compartilhada presa em transação
        except Exception:
            pass
        if _is_turso_blocked(_e):
            _turso_estado()["bloqueado"] = True


@st.cache_data(ttl=3600)
def _ler_alertas_para_exibir() -> dict:
    """Lê alertas ativos de alertas_disparados e monta o dict de exibição.
    Cache compartilhado entre sessões (ttl=3600) — sem side-effects."""
    hoje = datetime.now(tz=_BRT).date()
    conn = get_db()
    result = {"validade_30d": [], "pendencia_5d": [], "reconciliacao_gv": [],
              "aumento_estoque": [], "transferencia_saida": []}

    try:
        ads = conn.execute(
            "SELECT tipo, ref_chave, data_disparo FROM alertas_disparados"
        ).fetchall()
    except Exception:
        return result

    ativos: dict = {}
    for tipo, ref_chave, data_disparo_str in ads:
        try:
            data_disp = date.fromisoformat(data_disparo_str)
        except Exception:
            continue
        janela = 2 if tipo == "reconciliacao_gv" else 1
        if (hoje - data_disp).days <= janela:
            ativos.setdefault(tipo, set()).add(ref_chave)

    if "validade_30d" in ativos:
        chaves = ativos["validade_30d"]
        try:
            lotes = conn.execute(
                "SELECT produto, lote, vencimento FROM validade_lotes"
            ).fetchall()
            for produto, lote, venc_str in lotes:
                if f"{produto}|{lote}" in chaves:
                    try:
                        venc = date.fromisoformat(str(venc_str)[:10])
                        dias_rest = (venc - hoje).days
                        if 0 <= dias_rest <= 30:
                            nome_curto = produto.split(" - ")[-1][:40] if " - " in produto else produto[:40]
                            result["validade_30d"].append({
                                "produto": nome_curto,
                                "lote": lote,
                                "dias_restantes": dias_rest,
                            })
                    except Exception:
                        continue
        except Exception:
            pass

    if "pendencia_5d" in ativos:
        chaves = ativos["pendencia_5d"]
        try:
            for pid, data_reg in listar_pendencias_meta():
                if str(pid) in chaves:
                    result["pendencia_5d"].append({
                        "pid": pid,
                        "dias": _dias_desde(data_reg),
                        "data_reg": data_reg,
                    })
        except Exception:
            pass

    if "reconciliacao_gv" in ativos:
        chaves = ativos["reconciliacao_gv"]
        try:
            for item in checar_reconciliacao_gv():
                if f"{item['cooperado']}|{item['data_ref']}" in chaves:
                    result["reconciliacao_gv"].append(item)
        except Exception:
            pass

    if "aumento_estoque" in ativos:
        chaves = ativos["aumento_estoque"]
        try:
            aumentos = conn.execute(
                f"SELECT codigo, produto, {_SQL_ENTRADA}, detectado_em FROM variacao_estoque "
                f"WHERE {_SQL_ENTRADA} > 0 AND status = 'pendente'"
            ).fetchall()
            for codigo, produto, delta, detectado_em in aumentos:
                if f"{codigo}|{str(detectado_em)[:10]}" in chaves:
                    nome_curto = produto.split(" - ")[-1][:40] if " - " in produto else produto[:40]
                    result["aumento_estoque"].append({
                        "codigo": codigo,
                        "produto": nome_curto,
                        "delta": int(delta),
                    })
        except Exception:
            pass

    if "transferencia_saida" in ativos:
        chaves = ativos["transferencia_saida"]
        try:
            for g in checar_saidas_sem_venda():
                if f"{g['codigo']}|{g['dia']}" in chaves:
                    produto = str(g["produto"])
                    nome_curto = produto.split(" - ")[-1][:40] if " - " in produto else produto[:40]
                    result["transferencia_saida"].append({
                        "codigo": g["codigo"],
                        "produto": nome_curto,
                        "delta": -int(g["saida_total"]),
                        "vendido": int(g["vendido"]),
                    })
        except Exception:
            pass

    return result


def checar_e_registrar_alertas() -> dict:
    """
    Verifica condições de alerta, registra primeira detecção no banco e
    retorna alertas ainda dentro da janela de 2 dias de exibição.
    """
    from datetime import timedelta
    hoje = datetime.now(tz=_BRT).date()
    conn = get_db()
    result = {"validade_30d": [], "pendencia_5d": [], "reconciliacao_gv": [], "aumento_estoque": []}
    houve_escrita = False

    # ── Lotes com validade ≤ 30 dias ──────────────────────────────────────
    try:
        lotes = conn.execute(
            "SELECT produto, lote, vencimento FROM validade_lotes"
        ).fetchall()
        for produto, lote, venc_str in lotes:
            try:
                venc = date.fromisoformat(str(venc_str)[:10])
                dias_rest = (venc - hoje).days
                if 0 <= dias_rest <= 30:
                    chave = f"{produto}|{lote}"
                    rec = conn.execute(
                        "SELECT data_disparo FROM alertas_disparados WHERE tipo=? AND ref_chave=?",
                        ("validade_30d", chave),
                    ).fetchone()
                    if rec is None:
                        conn.execute(
                            "INSERT OR IGNORE INTO alertas_disparados (tipo, ref_chave, data_disparo) VALUES (?,?,?)",
                            ("validade_30d", chave, hoje.isoformat()),
                        )
                        houve_escrita = True
                        data_disparo = hoje
                    else:
                        data_disparo = date.fromisoformat(rec[0])
                    if (hoje - data_disparo).days <= 1:
                        nome_curto = produto.split(" - ")[-1][:40] if " - " in produto else produto[:40]
                        result["validade_30d"].append({
                            "produto": nome_curto,
                            "lote": lote,
                            "dias_restantes": dias_rest,
                        })
            except Exception:
                continue
    except Exception:
        pass

    # ── Pendências com mais de 5 dias ─────────────────────────────────────
    try:
        pendencias = listar_pendencias_meta()
        for pid, data_reg in pendencias:
            dias_pend = _dias_desde(data_reg)
            if dias_pend > 5:
                chave = str(pid)
                rec = conn.execute(
                    "SELECT data_disparo FROM alertas_disparados WHERE tipo=? AND ref_chave=?",
                    ("pendencia_5d", chave),
                ).fetchone()
                if rec is None:
                    conn.execute(
                        "INSERT OR IGNORE INTO alertas_disparados (tipo, ref_chave, data_disparo) VALUES (?,?,?)",
                        ("pendencia_5d", chave, hoje.isoformat()),
                    )
                    houve_escrita = True
                    data_disparo = hoje
                else:
                    data_disparo = date.fromisoformat(rec[0])
                if (hoje - data_disparo).days <= 1:
                    result["pendencia_5d"].append({
                        "pid": pid,
                        "dias": dias_pend,
                        "data_reg": data_reg,
                    })
    except Exception:
        pass

    # ── Conferência GV: vendas vs faturamento por cooperado ───────────────
    try:
        divergencias_gv = checar_reconciliacao_gv()
        for item in divergencias_gv:
            chave = f"{item['cooperado']}|{item['data_ref']}"
            rec = conn.execute(
                "SELECT data_disparo FROM alertas_disparados WHERE tipo=? AND ref_chave=?",
                ("reconciliacao_gv", chave),
            ).fetchone()
            if rec is None:
                conn.execute(
                    "INSERT OR IGNORE INTO alertas_disparados (tipo, ref_chave, data_disparo) VALUES (?,?,?)",
                    ("reconciliacao_gv", chave, hoje.isoformat()),
                )
                houve_escrita = True
                data_disparo = hoje
            else:
                data_disparo = date.fromisoformat(rec[0])
            if (hoje - data_disparo).days <= 2:
                result["reconciliacao_gv"].append(item)
    except Exception:
        pass

    # ── Aumentos de estoque ───────────────────────────────────────────────
    try:
        aumentos = conn.execute(
            f"SELECT codigo, produto, {_SQL_ENTRADA}, detectado_em FROM variacao_estoque "
            f"WHERE {_SQL_ENTRADA} > 0 AND status = 'pendente'"
        ).fetchall()
        for codigo, produto, delta, detectado_em in aumentos:
            chave = f"{codigo}|{str(detectado_em)[:10]}"
            rec = conn.execute(
                "SELECT data_disparo FROM alertas_disparados WHERE tipo=? AND ref_chave=?",
                ("aumento_estoque", chave),
            ).fetchone()
            if rec is None:
                conn.execute(
                    "INSERT OR IGNORE INTO alertas_disparados (tipo, ref_chave, data_disparo) VALUES (?,?,?)",
                    ("aumento_estoque", chave, hoje.isoformat()),
                )
                houve_escrita = True
                data_disparo = hoje
            else:
                data_disparo = date.fromisoformat(rec[0])
            if (hoje - data_disparo).days <= 1:
                nome_curto = produto.split(" - ")[-1][:40] if " - " in produto else produto[:40]
                result["aumento_estoque"].append({
                    "codigo": codigo,
                    "produto": nome_curto,
                    "delta": int(delta),
                })
    except Exception:
        pass

    # ── Limpeza de registros com mais de 5 dias ───────────────────────────
    try:
        cutoff = (hoje - timedelta(days=5)).isoformat()
        conn.execute("DELETE FROM alertas_disparados WHERE data_disparo < ?", (cutoff,))
        houve_escrita = True
    except Exception:
        pass

    if houve_escrita:
        try:
            conn.commit()
            sync_db()
        except Exception:
            pass

    return result


# ══════════════════════════════════════════════════════════════════════════════
# MURAL — funções CRUD
# ══════════════════════════════════════════════════════════════════════════════

@st.cache_data(ttl=60)
def get_mural_recados(tag: str | None = None) -> list:
    """Retorna lista de recados do mural (mais recentes primeiro)."""
    conn = get_db()
    try:
        if tag and tag != "all":
            rows = conn.execute(
                "SELECT id, autor, texto, tag, cor, criado_em, imagem, arquivado FROM mural_recados"
                " WHERE tag=? ORDER BY criado_em DESC",
                (tag,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT id, autor, texto, tag, cor, criado_em, imagem, arquivado FROM mural_recados"
                " ORDER BY criado_em DESC"
            ).fetchall()
        return rows
    except Exception as _e_db:
        _avisar_erro_banco('recados do Mural', _e_db)
        return []


# ══════════════════════════════════════════════════════════════════════════════
# AVARIAS — funções CRUD
# ══════════════════════════════════════════════════════════════════════════════

# Toda ação sobre uma avaria grava uma linha em avarias_log (origem 'app'); o
# MCP grava as dele com origem 'Claude (MCP)'. antes/depois são JSON com
# quantidade, motivo, status, resolvido_em e obs_resolucao (ou o balde/foto).
_ORIGEM_LOG_APP = "app"


def _estado_avaria(conn, avaria_id: int) -> dict | None:
    row = conn.execute(
        "SELECT qtd_avariada, motivo, status, resolvido_em, COALESCE(obs_resolucao, ''), "
        "conteudo_restante, COALESCE(unidade_conteudo, '') "
        "FROM avarias WHERE id = ?", (avaria_id,)
    ).fetchone()
    if not row:
        return None
    return {"quantidade": int(row[0] or 0), "motivo": row[1] or "", "status": row[2] or "",
            "resolvido_em": row[3] or "", "obs_resolucao": row[4] or "",
            "conteudo_restante": (float(row[5]) if row[5] is not None else None),
            "unidade_conteudo": row[6] or ""}


def _log_avaria(conn, avaria_id: int, acao: str, antes=None, depois=None):
    """Insere no avarias_log sem commit (vai junto com a alteração)."""
    import json as _json_av
    _j = lambda v: "" if v is None else _json_av.dumps(v, ensure_ascii=False)
    try:
        conn.execute(
            "INSERT INTO avarias_log (id_avaria, acao, antes, depois, quando, origem) VALUES (?, ?, ?, ?, ?, ?)",
            (avaria_id, acao, _j(antes), _j(depois),
             datetime.now(tz=_BRT).strftime("%Y-%m-%d %H:%M:%S"), _ORIGEM_LOG_APP),
        )
    except Exception as _e_log:
        # o histórico nunca bloqueia a ação em si
        print(f"[avarias_log] falhou ({acao} #{avaria_id}): {_e_log}")


def _limpar_caches_avarias():
    listar_avarias.clear()
    get_avarias_count_abertas.clear()
    listar_log_avarias.clear()


@st.cache_data(ttl=120)
def listar_log_avarias() -> dict:
    """{id_avaria: [ {acao, quando, origem, antes, depois}, ... ]} em ordem cronológica."""
    import json as _json_av
    out: dict = {}
    try:
        rows = get_db().execute(
            "SELECT id_avaria, acao, antes, depois, quando, origem FROM avarias_log ORDER BY id"
        ).fetchall()
    except Exception:
        return out
    for r in rows:
        def _p(t):
            if not t:
                return None
            try:
                return _json_av.loads(t)
            except Exception:
                return t
        out.setdefault(int(r[0]), []).append(
            {"acao": r[1], "antes": _p(r[2]), "depois": _p(r[3]), "quando": r[4] or "", "origem": r[5] or ""}
        )
    return out


_UNIDADES_CONTEUDO = ("L", "kg")


def _fmt_conteudo(valor, unidade) -> str:
    """73.8, 'L' -> '73,8 L'; 3.0, 'kg' -> '3 kg'; vazio -> 'a medir'."""
    if valor is None or (isinstance(valor, float) and pd.isna(valor)) or valor == "":
        return "a medir"
    try:
        v = float(valor)
    except (TypeError, ValueError):
        return "a medir"
    txt = (f"{v:.2f}".rstrip("0").rstrip(".")).replace(".", ",")
    return f"{txt} {unidade or 'L'}"


def _unidade_conteudo_sugerida(produto: str) -> str:
    """kg quando a embalagem do nome é em KG/G; L nos demais (L, ML ou sem tamanho)."""
    nome = str(produto or "").upper()
    if re.search(r"\d\s*(KG|G|GR|GRS)\b", nome) and not re.search(r"\d\s*(L|LT|LTS|ML)\b", nome):
        return "kg"
    return "L"


def _unidade_fisica(produto: str, qtd: int) -> str:
    """Nome da embalagem para a quantidade: balde (≥15 L), galão (5–14 L), frasco (<5 L / ml), un."""
    nome = str(produto or "").upper()
    plural = int(qtd or 0) != 1
    m = re.search(r"(\d+(?:[.,]\d+)?)\s*(L|LT|LTS|ML)\b", nome)
    if m:
        litros = float(m.group(1).replace(",", "."))
        if m.group(2) == "ML":
            litros /= 1000.0
        if litros >= 15:
            return "baldes" if plural else "balde"
        if litros >= 5:
            return "galões" if plural else "galão"
        return "frascos" if plural else "frasco"
    return "un."


def _fmt_nivel_log(n) -> str:
    """Nível do log: % ou 'a medir' (nível negativo/ausente = ainda não medido)."""
    try:
        n = float(n)
    except (TypeError, ValueError):
        return "a medir"
    return "a medir" if n < 0 else f"{n:.0f}%"


def _fmt_log_avaria(e: dict) -> str:
    """Uma linha de histórico, em texto curto."""
    a, d = e.get("antes") or {}, e.get("depois") or {}
    if not isinstance(a, dict):
        a = {}
    if not isinstance(d, dict):
        d = {}
    acao = e.get("acao", "")
    if acao == "criar":
        txt = f"registrada · {d.get('quantidade', '?')} un"
        if d.get("conteudo_restante") is not None:
            txt += f" · {_fmt_conteudo(d.get('conteudo_restante'), d.get('unidade_conteudo'))}"
    elif acao == "editar":
        partes = []
        if a.get("quantidade") != d.get("quantidade"):
            partes.append(f"qtd {a.get('quantidade')} → {d.get('quantidade')}")
        if a.get("motivo") != d.get("motivo"):
            partes.append(f"motivo “{a.get('motivo', '')}” → “{d.get('motivo', '')}”")
        if "conteudo_restante" in d and (
            a.get("conteudo_restante") != d.get("conteudo_restante")
            or (a.get("unidade_conteudo") or "") != (d.get("unidade_conteudo") or "")
        ):
            partes.append(
                f"conteúdo {_fmt_conteudo(a.get('conteudo_restante'), a.get('unidade_conteudo'))}"
                f" → {_fmt_conteudo(d.get('conteudo_restante'), d.get('unidade_conteudo'))}")
        txt = "editada · " + ("; ".join(partes) or "sem mudança")
    elif acao == "resolver":
        txt = "resolvida" + (f" · {d.get('obs_resolucao')}" if d.get("obs_resolucao") else "")
    elif acao == "reabrir":
        txt = "reaberta"
    elif acao == "conteudo_migrado":
        txt = f"conteúdo {_fmt_conteudo(d.get('conteudo_restante'), d.get('unidade_conteudo'))} (soma dos baldes medidos)"
    elif acao == "apagar":
        txt = "apagada"
    elif acao == "balde_add":
        txt = "＋ balde" + (f" ({_fmt_nivel_log(d.get('nivel'))})" if "nivel" in d else "")
    elif acao == "balde_rm":
        txt = "✕ balde" + (f" ({_fmt_nivel_log(a.get('nivel'))})" if "nivel" in a else "")
    elif acao == "nivel":
        txt = f"nível {_fmt_nivel_log(a.get('nivel'))} → {_fmt_nivel_log(d.get('nivel'))}"
    elif acao == "foto_add":
        txt = "＋ foto"
    elif acao == "foto_rm":
        txt = "✕ foto"
    else:
        txt = acao
    q = str(e.get("quando", ""))
    try:
        q = datetime.strptime(q[:19], "%Y-%m-%d %H:%M:%S").strftime("%d/%m %H:%M")
    except Exception:
        pass
    return f"{q} · {txt} · {e.get('origem') or 'app'}"


@st.cache_data(ttl=120)
def listar_avarias(apenas_abertas: bool = False, apenas_resolvidas: bool = False) -> pd.DataFrame:
    cols = ["id", "codigo", "produto", "qtd_avariada", "motivo", "status",
            "registrado_em", "resolvido_em", "capacidade_litros", "foto_base64",
            "obs_resolucao", "origem", "conteudo_restante", "unidade_conteudo"]
    try:
        query = """SELECT id, codigo, produto, qtd_avariada, motivo, status,
                          registrado_em, resolvido_em, capacidade_litros,
                          COALESCE(foto_base64, '') AS foto_base64,
                          COALESCE(obs_resolucao, '') AS obs_resolucao,
                          COALESCE(origem, '') AS origem,
                          conteudo_restante,
                          COALESCE(unidade_conteudo, '') AS unidade_conteudo
                   FROM avarias"""
        if apenas_abertas:
            query += " WHERE status = 'aberto'"
        elif apenas_resolvidas:
            query += " WHERE status = 'resolvido'"
        query += (" ORDER BY resolvido_em DESC" if apenas_resolvidas else " ORDER BY registrado_em DESC")
        rows = get_db().execute(query).fetchall()
        return pd.DataFrame(rows, columns=cols)
    except Exception as _e_db:
        _avisar_erro_banco('avarias', _e_db)
        return pd.DataFrame(columns=cols)


def resolver_avaria(avaria_id: int, observacao: str = ""):
    try:
        conn = get_db()
        now = datetime.now(tz=_BRT).strftime("%Y-%m-%d %H:%M:%S")
        obs = " ".join(str(observacao or "").split())[:300]
        antes = _estado_avaria(conn, avaria_id)
        conn.execute(
            "UPDATE avarias SET status = 'resolvido', resolvido_em = ?, obs_resolucao = ? WHERE id = ?",
            (now, obs, avaria_id)
        )
        if antes is not None:
            _log_avaria(conn, avaria_id, "resolver", antes,
                        {**antes, "status": "resolvido", "resolvido_em": now, "obs_resolucao": obs})
        conn.commit()
        sync_db()
        _limpar_caches_avarias()
    except Exception as e:
        st.error(f"❌ Erro ao resolver avaria: {_msg_erro_banco(e)}")


def deletar_avaria(avaria_id: int):
    try:
        conn = get_db()
        antes = _estado_avaria(conn, avaria_id)
        if antes is not None:
            _r = conn.execute("SELECT codigo, produto, registrado_em FROM avarias WHERE id = ?",
                              (avaria_id,)).fetchone()
            _bal = conn.execute("SELECT uid, nivel FROM avaria_unidades WHERE avaria_id = ? ORDER BY id",
                                (avaria_id,)).fetchall()
            _nf = conn.execute("SELECT COUNT(*) FROM avaria_fotos WHERE avaria_id = ?",
                               (avaria_id,)).fetchone()[0]
            antes.update({"codigo": _r[0], "produto": _r[1], "registrado_em": _r[2],
                          "baldes": [{"uid": b[0], "nivel": float(b[1])} for b in _bal],
                          "fotos": int(_nf or 0)})
        conn.execute("DELETE FROM avaria_unidades WHERE avaria_id = ?", (avaria_id,))
        conn.execute("DELETE FROM avaria_fotos WHERE avaria_id = ?", (avaria_id,))
        conn.execute("DELETE FROM avarias WHERE id = ?", (avaria_id,))
        if antes is not None:
            _log_avaria(conn, avaria_id, "apagar", antes, None)
        conn.commit()
        sync_db()
        _limpar_caches_avarias()
    except Exception as e:
        st.error(f"❌ Erro ao deletar avaria: {_msg_erro_banco(e)}")


def ajustar_qtd_manual(codigo: str, nova_qtd: int) -> tuple:
    """Atualiza qtd_sistema de um produto manualmente, recalculando diferenca/status."""
    try:
        conn = get_db()
        row = conn.execute(
            "SELECT produto, qtd_fisica, nota, status FROM estoque_mestre WHERE codigo = ?", (codigo,)
        ).fetchone()
        if not row:
            return (False, f"Código '{codigo}' não encontrado no mestre.")
        produto, qtd_fisica, nota, status_atual = row
        qtd_fisica = qtd_fisica if qtd_fisica is not None else nova_qtd
        diferenca = qtd_fisica - nova_qtd
        if diferenca < 0:
            novo_status = "falta"
        elif diferenca > 0:
            novo_status = "sobra"
        else:
            novo_status = "ok"
        conn.execute(
            "UPDATE estoque_mestre SET qtd_sistema = ?, diferenca = ?, status = ? WHERE codigo = ?",
            (nova_qtd, diferenca, novo_status, codigo),
        )
        conn.commit()
        sync_db()
        return (True, f"✅ {produto} ({codigo}) → {nova_qtd} un. salvo.")
    except Exception as e:
        return (False, f"❌ Erro ao ajustar: {_msg_erro_banco(e)}")


# Produto que zerou continua no estoque_mestre com saldo 0, para não sumir das
# buscas (buscar_produto/ficha_produto do MCP, códigos irmãos por nome). As
# telas de estoque filtram qtd_sistema > 0 (get_current_stock, progresso do
# ciclo). Status, divergência e ciclo voltam ao neutro: o produto movimentou.
_SQL_ZERAR_MESTRE = """
    UPDATE estoque_mestre SET
        qtd_sistema = 0, qtd_fisica = 0, diferenca = 0, nota = '', status = 'ok',
        status_ciclo = '', qtd_contada_ciclo = NULL,
        qtd_sistema_na_contagem = NULL, contado_ciclo_em = '',
        ultima_contagem = ?
    WHERE codigo IN ({ph})
"""


def _zerar_no_mestre(conn, codigos, now: str) -> None:
    """Zera (em vez de apagar) os códigos no estoque_mestre."""
    for chunk in _chunks(list(codigos), 400):
        conn.execute(_SQL_ZERAR_MESTRE.format(ph=",".join("?" * len(chunk))), [now, *chunk])


def excluir_produto_mestre(codigo: str) -> tuple:
    """
    Remove um produto do estoque mestre pelo código exato.
    Não afeta nenhuma outra tabela (vendas, lançamentos, etc.).
    """
    try:
        conn = get_db()
        row = conn.execute(
            "SELECT produto, qtd_sistema FROM estoque_mestre WHERE codigo = ?", (codigo,)
        ).fetchone()
        if not row:
            return (False, f"Código '{codigo}' não encontrado no mestre.")
        conn.execute("DELETE FROM estoque_mestre WHERE codigo = ?", (codigo,))
        conn.commit()
        sync_db()
        return (True, f"✅ Registro '{codigo} — {row[0]}' ({row[1]} un.) removido do mestre.")
    except Exception as e:
        return (False, f"❌ Erro ao excluir: {_msg_erro_banco(e)}")


@st.cache_data(ttl=60)
def get_avarias_count_abertas() -> int:
    try:
        row = get_db().execute("SELECT COUNT(*) FROM avarias WHERE status = 'aberto'").fetchone()
        return row[0] if row else 0
    except Exception:
        return 0


def registrar_avaria(codigo: str, produto: str, qtd: int, motivo: str,
                     conteudo: float | None = None, unidade: str = "L"):
    try:
        conn = get_db()
        now = datetime.now(tz=_BRT).strftime("%Y-%m-%d %H:%M:%S")
        unidade = unidade if unidade in _UNIDADES_CONTEUDO else _unidade_conteudo_sugerida(produto)
        conteudo = None if conteudo is None else round(float(conteudo), 3)
        # INSERT avaria — sem commit ainda para last_insert_rowid() funcionar
        conn.execute(
            """INSERT INTO avarias (codigo, produto, qtd_avariada, motivo, status,
                                    registrado_em, conteudo_restante, unidade_conteudo)
               VALUES (?, ?, ?, ?, 'aberto', ?, ?, ?)""",
            (codigo, produto, qtd, motivo, now, conteudo, unidade)
        )
        avaria_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        if avaria_id:
            _log_avaria(conn, int(avaria_id), "criar", None,
                        {"quantidade": int(qtd), "motivo": motivo, "status": "aberto",
                         "resolvido_em": "", "obs_resolucao": "",
                         "conteudo_restante": conteudo, "unidade_conteudo": unidade})
        # Um único commit para os inserts
        conn.commit()
        sync_db()
        _limpar_caches_avarias()
        return True
    except Exception as e:
        st.error(f"❌ Erro ao registrar avaria: {_msg_erro_banco(e)}")
        return False


def editar_avaria_app(avaria_id: int, qtd: int, motivo: str,
                      conteudo: float | None, unidade: str) -> bool:
    """Edita quantidade, motivo e conteúdo restante (L/kg). Não mexe no saldo."""
    try:
        conn = get_db()
        antes = _estado_avaria(conn, avaria_id)
        if antes is None:
            st.error("Avaria não encontrada.")
            return False
        unidade = unidade if unidade in _UNIDADES_CONTEUDO else "L"
        conteudo = None if conteudo is None else round(float(conteudo), 3)
        depois = {**antes, "quantidade": int(qtd), "motivo": motivo,
                  "conteudo_restante": conteudo, "unidade_conteudo": unidade}
        if depois == antes:
            return True
        conn.execute(
            "UPDATE avarias SET qtd_avariada = ?, motivo = ?, conteudo_restante = ?, "
            "unidade_conteudo = ? WHERE id = ?",
            (int(qtd), motivo, conteudo, unidade, avaria_id),
        )
        _campos = ("quantidade", "motivo", "conteudo_restante", "unidade_conteudo")
        _log_avaria(conn, avaria_id, "editar",
                    {k: antes[k] for k in _campos}, {k: depois[k] for k in _campos})
        conn.commit()
        sync_db()
        _limpar_caches_avarias()
        return True
    except Exception as e:
        st.error(f"❌ Erro ao editar avaria: {_msg_erro_banco(e)}")
        return False


def listar_fotos_avaria(avaria_id: int) -> list[dict]:
    """Retorna lista de fotos de uma avaria, ordenadas por id."""
    try:
        rows = get_db().execute(
            "SELECT id, avaria_id, foto_base64, registrado_em "
            "FROM avaria_fotos WHERE avaria_id = ? ORDER BY id",
            (avaria_id,)
        ).fetchall()
        return [{"id": r[0], "avaria_id": r[1], "foto_base64": r[2], "registrado_em": r[3]}
                for r in rows]
    except Exception as _e_db:
        _avisar_erro_banco('fotos de avaria', _e_db)
        return []


def adicionar_foto_avaria(avaria_id: int, foto_bytes: bytes) -> bool:
    """Comprime a foto (max 1600px, JPEG 82%) e insere na tabela avaria_fotos."""
    try:
        img = Image.open(io.BytesIO(foto_bytes)).convert("RGB")
        img.thumbnail((1600, 1600), Image.LANCZOS)
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=82, optimize=True)
        foto_b64 = base64.b64encode(buf.getvalue()).decode("utf-8")
        now = datetime.now(tz=_BRT).strftime("%Y-%m-%d %H:%M:%S")
        conn = get_db()
        conn.execute(
            "INSERT INTO avaria_fotos (avaria_id, foto_base64, registrado_em) VALUES (?, ?, ?)",
            (avaria_id, foto_b64, now)
        )
        _log_avaria(conn, avaria_id, "foto_add", None, {"registrado_em": now})
        listar_log_avarias.clear()
        conn.commit()
        sync_db()
        return True
    except Exception as e:
        st.error(f"❌ Erro ao salvar foto: {_msg_erro_banco(e)}")
        return False


def remover_foto_item(foto_id: int):
    """Remove uma foto individual da tabela avaria_fotos pelo id."""
    try:
        conn = get_db()
        _f = conn.execute("SELECT avaria_id, registrado_em FROM avaria_fotos WHERE id = ?", (foto_id,)).fetchone()
        conn.execute("DELETE FROM avaria_fotos WHERE id = ?", (foto_id,))
        if _f:
            _log_avaria(conn, int(_f[0]), "foto_rm", {"foto_id": int(foto_id), "registrado_em": _f[1]}, None)
            listar_log_avarias.clear()
        conn.commit()
        sync_db()
    except Exception as e:
        st.error(f"❌ Erro ao remover foto: {_msg_erro_banco(e)}")


# ══════════════════════════════════════════════════════════════════════════════
# PRODUTOS IGNORADOS — inseridos por engano na planilha
# Estes itens são filtrados em TODO o sistema (leitura e importação).
# ══════════════════════════════════════════════════════════════════════════════
_PRODUTOS_IGNORADOS: frozenset[str] = frozenset({
    "AÇÚCAR",
    "ACUCAR",
    "ARQUIVO MORTO",
    # Adicione outros nomes (em MAIÚSCULAS) conforme necessário:
    # "OUTRO PRODUTO ERRADO",
})


def _is_produto_ignorado(nome: str) -> bool:
    """Retorna True se o produto deve ser ignorado em todo o sistema."""
    return str(nome).strip().upper() in _PRODUTOS_IGNORADOS


# ══════════════════════════════════════════════════════════════════════════════
# BLACKLIST DE REPOSIÇÃO
# ══════════════════════════════════════════════════════════════════════════════
CATEGORIAS_EXCLUIDAS_REPOSICAO = frozenset({
    # Defensivos / campo
    "HERBICIDAS", "FUNGICIDAS", "INSETICIDAS", "NEMATICIDAS", "ÓLEOS",
    "ADUBOS FOLIARES", "ADUBOS QUÍMICOS", "ADUBOS CORRETIVOS",
    "ADJUVANTES", "ADJUVANTES/ESPALHANTES ADESIVO", "SUPLEMENTO MINERAL",
    # Sementes
    "SEMENTES",
    # Veterinários / medicamentos (todos os grupos do BI)
    "MEDICAMENTOS", "MEDICAMENTOS VETERINÁRIOS", "MEDICAMENTOS VETERINARIOS",
    "VACINA AFTOSA", "VACINAS DIVERSAS/SOROS",
    "ANTIBIOTICOS/ANTI-INFLAMATORIO",
    "ANESTESICO/ANALGESICO/DIURETIC",
    "ANTITOXICOS",
    "VERMIFUGOS",
    "MOSQUICIDA/CARRAPATICIDA/BERNI",
    "UNGUENTOS/POMADAS",
    "HOMEOPATICO",
    "HORMONIOS LEITEIROS",
    "TONICO MINERAL/VITAMINAS",
    "REPRODUCAO ANIMAL",
    "REPRODUTORES",
    "IDENTIFICACAO ANIMAL",
    "INOCULANTES P/ SILAGEM",
    "DIETA ANIMAL",
    "RATICIDAS",
})

# Categorias exibidas na aba Contagem
CATEGORIAS_CONTAGEM = frozenset({
    "HERBICIDAS", "INSETICIDAS", "FUNGICIDAS",
    "ÓLEOS", "ADJUVANTES", "ADJUVANTES/ESPALHANTES ADESIVO",
    "SUPLEMENTO MINERAL", "MATURADORES",
    "BIOLOGICOS E INOCULANTES", "INOCULANTES", "INOCULANTES P/ SILAGEM",
    "ADUBOS QUÍMICOS",
    "ADUBOS FOLIARES", "ADUBO FOLIAR",
})

CATEGORIA_PRIORITY = [
    "HERBICIDAS", "FUNGICIDAS", "INSETICIDAS", "NEMATICIDAS",
    "ADUBOS FOLIARES", "ADUBOS QUÍMICOS", "ADUBOS CORRETIVOS",
    "ADJUVANTES", "ÓLEOS", "SEMENTES", "MEDICAMENTOS",
]
_CAT_PRIORITY_MAP = {cat: i for i, cat in enumerate(CATEGORIA_PRIORITY)}


# ══════════════════════════════════════════════════════════════════════════════
# LEITURAS DO BANCO — simples e diretas
# ══════════════════════════════════════════════════════════════════════════════
_STOCK_COLS = ["codigo", "produto", "categoria", "qtd_sistema", "qtd_fisica",
               "diferenca", "nota", "status", "ultima_contagem", "criado_em", "observacoes",
               "status_ciclo", "qtd_contada_ciclo", "qtd_sistema_na_contagem", "contado_ciclo_em"]


@st.cache_data(ttl=600)
def get_current_stock() -> pd.DataFrame:
    try:
        # Produto zerado fica no mestre só para as buscas e os códigos irmãos
        # (_zerar_no_mestre); as telas de estoque mostram o que tem saldo.
        rows = get_db().execute(
            "SELECT * FROM estoque_mestre WHERE qtd_sistema != 0 ORDER BY categoria, produto"
        ).fetchall()
        df = pd.DataFrame(rows, columns=_STOCK_COLS)
        if not df.empty and _PRODUTOS_IGNORADOS:
            df = df[~df["produto"].str.strip().str.upper().isin(_PRODUTOS_IGNORADOS)]
        if not df.empty:
            # Uma contagem cíclica só é divergência de fato se a quantidade contada
            # difere da do sistema. Registros com status_ciclo='divergencia' mas
            # qtd_contada_ciclo == qtd_sistema_na_contagem (ex: confirmação sem
            # diferença feita em qualquer app sincronizado) contam como OK.
            _falso_positivo = (
                (df["status_ciclo"] == "divergencia")
                & df["qtd_contada_ciclo"].notna()
                & df["qtd_sistema_na_contagem"].notna()
                & (df["qtd_contada_ciclo"] == df["qtd_sistema_na_contagem"])
            )
            df.loc[_falso_positivo, "status_ciclo"] = "ok"
        return df
    except Exception as e:
        st.warning(f"⚠️ Erro ao carregar estoque: {_msg_erro_banco(e)}")
        return pd.DataFrame(columns=_STOCK_COLS)


@st.cache_data(ttl=600)
def get_stock_count() -> int:
    try:
        row = get_db().execute("SELECT COUNT(*) FROM estoque_mestre WHERE qtd_sistema != 0").fetchone()
        return row[0] if row else 0
    except Exception:
        return 0


@st.cache_data(ttl=60)
def get_reposicao_pendente() -> pd.DataFrame:
    cols = ["id", "codigo", "produto", "categoria", "qtd_vendida", "qtd_estoque", "criado_em"]
    try:
        conn = get_db()
        excl = list(CATEGORIAS_EXCLUIDAS_REPOSICAO)
        ph = ",".join(["?" for _ in excl])
        rows = conn.execute(f"""
            SELECT r.id, r.codigo, r.produto, r.categoria, r.qtd_vendida,
                   COALESCE(e.qtd_sistema, 0) AS qtd_estoque, r.criado_em
            FROM reposicao_loja r
            LEFT JOIN estoque_mestre e ON r.codigo = e.codigo
            WHERE r.reposto = 0 AND r.qtd_vendida > 0
              AND UPPER(r.categoria) NOT IN ({ph})
            ORDER BY r.criado_em DESC
        """, excl).fetchall()
        return pd.DataFrame(rows, columns=cols)
    except Exception as e:
        st.warning(f"⚠️ Erro ao buscar reposição: {_msg_erro_banco(e)}")
        return pd.DataFrame(columns=cols)


@st.cache_data(ttl=600)
def get_historico_uploads() -> pd.DataFrame:
    cols = ["data", "tipo", "arquivo", "total_produtos_lote", "novos", "atualizados", "divergentes"]
    try:
        rows = get_db().execute(
            "SELECT data, tipo, arquivo, total_produtos_lote, novos, atualizados, divergentes "
            "FROM historico_uploads ORDER BY id DESC LIMIT 20"
        ).fetchall()
        return pd.DataFrame(rows, columns=cols)
    except Exception as _e_db:
        _avisar_erro_banco('histórico de uploads', _e_db)
        return pd.DataFrame(columns=cols)


# ══════════════════════════════════════════════════════════════════════════════
# PRINCÍPIOS ATIVOS — mapeamento produto ↔ princípio ativo
# ══════════════════════════════════════════════════════════════════════════════

_PA_COLS = ["produto", "principio_ativo", "categoria"]


def load_principios_ativos_from_excel(filepath) -> list:
    """
    Lê o Excel de princípios ativos e retorna lista de dicts.
    Suporta dois formatos:
      - Formato simples (única aba): colunas Produto, Princípio Ativo[, Categoria]
      - Formato produtos_CAMDA.xlsx (3 abas): Herbicidas / Inseticidas e Acaricidas / Fungicidas
    """
    try:
        xls = pd.ExcelFile(filepath)
        abas_camda = {"Herbicidas", "Inseticidas e Acaricidas", "Fungicidas"}
        abas_presentes = set(xls.sheet_names)

        # ── Formato multi-aba (produtos_CAMDA.xlsx) ──────────────────────────
        if abas_camda & abas_presentes:
            records = []
            for aba in ["Herbicidas", "Inseticidas e Acaricidas", "Fungicidas"]:
                if aba not in abas_presentes:
                    continue
                df = pd.read_excel(xls, sheet_name=aba)
                col_prod = col_pa = col_cat = None
                for c in df.columns:
                    cu = str(c).strip().upper()
                    if cu == "PRODUTO":
                        col_prod = c
                    elif "PRINC" in cu or "ATIVO" in cu:
                        col_pa = c
                    elif "CATEG" in cu:
                        col_cat = c
                if not col_prod or not col_pa:
                    continue
                for _, row in df.iterrows():
                    prod = str(row.get(col_prod, "")).strip()
                    pa = str(row.get(col_pa, "")).strip()
                    cat = str(row.get(col_cat, "")).strip() if col_cat else aba
                    if prod and pa and prod.upper() not in ("NAN", "NONE") and pa.upper() not in ("NAN", "NONE"):
                        records.append({"produto": prod, "principio_ativo": pa, "categoria": cat})
            return records

        # ── Formato simples (aba única) ──────────────────────────────────────
        df = pd.read_excel(xls, header=0)
        col_prod = col_pa = col_cat = None
        for c in df.columns:
            cu = str(c).strip().upper()
            if cu == "PRODUTO":
                col_prod = c
            elif "PRINC" in cu or "ATIVO" in cu:
                col_pa = c
            elif "CATEG" in cu:
                col_cat = c
        if not col_prod or not col_pa:
            return []
        records = []
        for _, row in df.iterrows():
            prod = str(row.get(col_prod, "")).strip()
            pa = str(row.get(col_pa, "")).strip()
            cat = str(row.get(col_cat, "")).strip() if col_cat else ""
            if prod and pa and prod.upper() not in ("NAN", "NONE") and pa.upper() not in ("NAN", "NONE"):
                records.append({"produto": prod, "principio_ativo": pa, "categoria": cat})
        return records
    except Exception:
        return []


def sync_principios_ativos(records: list):
    """Sincroniza tabela de princípios ativos no banco."""
    if not records:
        return
    try:
        conn = get_db()
        conn.execute("DELETE FROM principios_ativos")
        conn.executemany(
            "INSERT INTO principios_ativos (produto, principio_ativo, categoria) VALUES (?, ?, ?)",
            [(r["produto"], r["principio_ativo"], r["categoria"]) for r in records]
        )
        conn.commit()
        sync_db()
    except Exception:
        pass


def upsert_principio_ativo(produto: str, principio_ativo: str, categoria: str = "") -> bool:
    """Insere ou atualiza o mapeamento de um único produto."""
    try:
        conn = get_db()
        prod_key = produto.strip().upper()
        conn.execute("DELETE FROM principios_ativos WHERE produto = ?", (prod_key,))
        conn.execute(
            "INSERT INTO principios_ativos (produto, principio_ativo, categoria) VALUES (?, ?, ?)",
            (prod_key, principio_ativo.strip(), categoria.strip()),
        )
        conn.commit()
        sync_db()
        get_principios_ativos.clear()
        get_pa_count.clear()
        get_produtos_sem_principio_ativo.clear()
        return True
    except Exception:
        return False


_PA_IDX_CACHE: dict = {"key": None, "idx": None}


def _auto_cache_principios_ativos(produtos: list, conn) -> int:
    """Busca automaticamente o princípio ativo de cada produto via lookup fuzzy e
    persiste no banco caso ainda não exista registro exato para aquele nome.

    Garante que um produto que volta ao estoque (após ter esgotado) já encontre
    seu P.A. salvo sem precisar redigitar.

    Args:
        produtos: lista de nomes de produtos (strings) a verificar.
        conn: conexão com o banco de dados aberta.

    Returns:
        Número de novos mapeamentos salvos.
    """
    if not produtos:
        return 0
    try:
        # Nomes já persistidos no banco (chaves exatas — uppercase)
        rows = conn.execute(
            "SELECT produto, principio_ativo, categoria FROM principios_ativos"
        ).fetchall()
        pa_db: dict[str, tuple] = {
            str(r[0]).strip().upper(): (str(r[1]).strip(), str(r[2]).strip())
            for r in rows
        }

        # Mapa combinado: Excel (catálogo) + banco (prioridade ao banco)
        mapa_excel = carregar_mapa_produtos_camda()
        mapa_combinado: dict[str, str] = {**mapa_excel}
        for k, (pa, _) in pa_db.items():
            mapa_combinado[k] = pa

        if not mapa_combinado:
            return 0

        # Índice de nomes é caro de construir; cachear enquanto catálogo/banco não mudam de tamanho
        cache_key = (len(mapa_excel), len(pa_db))
        if _PA_IDX_CACHE.get("key") != cache_key:
            _PA_IDX_CACHE["key"] = cache_key
            _PA_IDX_CACHE["idx"] = _build_pa_lookup(mapa_combinado)
        _idx = _PA_IDX_CACHE["idx"]

        inserir: list[tuple] = []
        for produto in produtos:
            nome_u = str(produto).strip().upper()
            if not nome_u or nome_u in ("NAN", "NONE"):
                continue
            # Já existe registro exato → não sobrescrever
            if nome_u in pa_db:
                continue
            # semelhança (fuzzy) NÃO é gravada: um palpite errado virava cadastro
            # exato para sempre (ex.: Amox JA → Doramectina)
            pa = _lookup_pa_from_index(produto, *_idx, permitir_fuzzy=False)
            if pa:
                inserir.append((nome_u, pa, ""))

        if inserir:
            conn.executemany(
                "INSERT INTO principios_ativos (produto, principio_ativo, categoria) VALUES (?, ?, ?)",
                inserir,
            )
        return len(inserir)
    except Exception:
        return 0


@st.cache_data(ttl=300)
def get_principios_ativos() -> pd.DataFrame:
    """Retorna DataFrame com mapeamento produto ↔ princípio ativo."""
    try:
        rows = get_db().execute("SELECT produto, principio_ativo, categoria FROM principios_ativos").fetchall()
        return pd.DataFrame(rows, columns=_PA_COLS)
    except Exception as _e_db:
        _avisar_erro_banco('princípios ativos', _e_db)
        return pd.DataFrame(columns=_PA_COLS)


@st.cache_data(ttl=300)
def get_pa_count() -> int:
    try:
        row = get_db().execute("SELECT COUNT(*) FROM principios_ativos").fetchone()
        return row[0] if row else 0
    except Exception:
        return 0


# ── Fabricantes ──────────────────────────────────────────────────────────────

@st.cache_data(ttl=300)
def get_fabricantes_produtos() -> pd.DataFrame:
    """Retorna DataFrame com colunas [id, fabricante, produto]."""
    try:
        rows = get_db().execute(
            "SELECT id, fabricante, produto FROM fabricantes_produtos ORDER BY fabricante, produto"
        ).fetchall()
        return pd.DataFrame(rows, columns=["id", "fabricante", "produto"])
    except Exception as _e_db:
        _avisar_erro_banco('fabricantes', _e_db)
        return pd.DataFrame(columns=["id", "fabricante", "produto"])


def upsert_fabricante_produto(fabricante: str, produto: str) -> bool:
    """Cadastra ou ignora associação fabricante ↔ produto. Retorna True em sucesso."""
    try:
        fab = fabricante.strip()
        prod = produto.strip()
        if not fab or not prod:
            return False
        get_db().execute(
            "INSERT OR IGNORE INTO fabricantes_produtos (fabricante, produto) VALUES (?, ?)",
            (fab, prod),
        )
        get_db().commit()
        sync_db()
        return True
    except Exception:
        return False


def delete_fabricante_produto(row_id: int) -> bool:
    """Remove uma linha da tabela fabricantes_produtos pelo id."""
    try:
        get_db().execute("DELETE FROM fabricantes_produtos WHERE id = ?", (row_id,))
        get_db().commit()
        sync_db()
        return True
    except Exception:
        return False


def delete_fabricante(fabricante: str) -> bool:
    """Remove todas as associações de um fabricante."""
    try:
        get_db().execute("DELETE FROM fabricantes_produtos WHERE fabricante = ?", (fabricante.strip(),))
        get_db().commit()
        sync_db()
        return True
    except Exception:
        return False


# ── Estocados de Cooperados ───────────────────────────────────────────────────

@st.cache_data(ttl=600)
def get_estocados_ativos() -> pd.DataFrame:
    cols = ["id", "produto", "cooperado", "quantidade", "data_entrada", "observacao"]
    try:
        rows = get_db().execute("""
            SELECT id, produto, cooperado, quantidade, data_entrada, observacao
            FROM estocados_cooperados
            WHERE ativo = 1
            ORDER BY produto
        """).fetchall()
        return pd.DataFrame(rows, columns=cols)
    except Exception as _e_db:
        _avisar_erro_banco('estocados de cooperados', _e_db)
        return pd.DataFrame(columns=cols)


def inserir_estocado(produto: str, cooperado: str, quantidade: int,
                     observacao: str = "") -> bool:
    try:
        conn = get_db()
        conn.execute("""
            INSERT INTO estocados_cooperados
                (produto, cooperado, quantidade, data_entrada, observacao, ativo)
            VALUES (?, ?, ?, ?, ?, 1)
        """, (produto, cooperado, quantidade,
              datetime.now().strftime("%Y-%m-%d"), observacao))
        conn.commit()
        sync_db()
        get_estocados_ativos.clear()
        get_estocados_count_ativos.clear()
        return True
    except Exception as e:
        st.error(f"❌ Erro ao inserir estocado: {_msg_erro_banco(e)}")
        return False


def baixar_estocado(estocado_id: int) -> bool:
    try:
        conn = get_db()
        conn.execute(
            "UPDATE estocados_cooperados SET ativo = 0 WHERE id = ?",
            (estocado_id,)
        )
        conn.commit()
        sync_db()
        get_estocados_ativos.clear()
        get_estocados_count_ativos.clear()
        return True
    except Exception as e:
        st.error(f"❌ Erro ao dar baixa: {_msg_erro_banco(e)}")
        return False


@st.cache_data(ttl=600)
def get_estocados_count_ativos() -> int:
    try:
        row = get_db().execute(
            "SELECT COUNT(*) FROM estocados_cooperados WHERE ativo = 1"
        ).fetchone()
        return row[0] if row else 0
    except Exception:
        return 0


def get_estocados_por_produto(produto: str) -> list:
    """Retorna estocados ativos cujo nome tem relação de substring bidirecional com o produto buscado (case-insensitive).
    Usa get_estocados_ativos() cacheado para evitar N+1 queries ao chamar em loop.
    """
    try:
        df = get_estocados_ativos()
        if df.empty:
            return []
        busca = produto.strip().upper()
        resultado = []
        for _, row in df.iterrows():
            nome = str(row["produto"] or "").strip().upper()
            if nome and (busca in nome or nome in busca):
                resultado.append((row["cooperado"], row["quantidade"], row["observacao"]))
        return resultado
    except Exception as e:
        import logging
        logging.warning(f"get_estocados_por_produto erro: {e}")
        return []


# ── Materiais em Poder de Terceiros (MATR480) ─────────────────────────────────

def _agrupar_saldos_terceiros(linhas) -> dict:
    """Agrega saldo e quantidade original por (cooperado, código do produto).

    `linhas` é um iterável de tuplas
    (razao_social, codigo_produto, descricao, grupo, saldo, qtd_original).
    Retorna {(cooperado, codigo): {"descricao", "grupo", "saldo", "original"}}.
    """
    def _num(valor) -> float:
        try:
            return float(valor or 0)
        except (TypeError, ValueError):
            return 0.0

    agg: dict[tuple[str, str], dict] = {}
    for razao, codigo, descricao, grupo, saldo, original in linhas:
        razao = (razao or "").strip()
        codigo = (codigo or "").strip()
        if not razao:
            continue
        descricao = (descricao or "").strip()
        grupo = (grupo or "").strip()
        chave = (razao, codigo)
        atual = agg.get(chave)
        if atual is None:
            agg[chave] = {
                "descricao": descricao, "grupo": grupo,
                "saldo": _num(saldo), "original": _num(original),
            }
        else:
            atual["saldo"] += _num(saldo)
            atual["original"] += _num(original)
            if not atual["descricao"]:
                atual["descricao"] = descricao
            if not atual["grupo"]:
                atual["grupo"] = grupo
    return agg


def _itens_com_material_novo(antes: dict, depois: dict) -> set:
    """Pares (cooperado, produto) que ganharam material no relatório novo.

    Conta produto inédito, quantidade a mais do mesmo produto e nota nova —
    `original` (o que já chegou) só cresce, então pega até o caso em que o
    cooperado comprou mais e retirou no mesmo intervalo, deixando o saldo menor.
    Só o item que mudou volta para a fila: o resto do que já foi separado fica.
    """
    itens: set = set()
    for (cooperado, codigo), dados in depois.items():
        anterior = antes.get((cooperado, codigo))
        saldo_anterior = anterior["saldo"] if anterior else 0.0
        orig_anterior = anterior["original"] if anterior else 0.0
        if (dados["saldo"] - saldo_anterior > 0.001
                or dados["original"] - orig_anterior > 0.001):
            itens.add((cooperado, dados["descricao"]))
    return itens


def _registrar_retiradas_terceiros(
    conn, antes: dict, depois: dict, data_movimento: str, data_ref_anterior: str
) -> int:
    """Compara os saldos do relatório anterior com os do novo e grava as quedas.

    Cada item cujo saldo diminuiu vira uma linha em `retiradas_terceiros`:
    o cooperado retirou aquela quantidade. Itens que sumiram do relatório são
    tratados como saldo zero (retirada total). Aumentos de saldo são entradas
    novas e não são registrados aqui.
    """
    if not antes:
        return 0
    now = datetime.now(tz=_BRT).strftime("%Y-%m-%d %H:%M:%S")
    registrados = 0
    for chave, dados_ant in antes.items():
        cooperado, codigo = chave
        qtd_ant = dados_ant["saldo"]
        dados_atu = depois.get(chave)
        qtd_atu = dados_atu["saldo"] if dados_atu else 0.0
        retirada = qtd_ant - qtd_atu
        if retirada <= 0.001:
            continue
        descricao = dados_ant["descricao"] or (dados_atu or {}).get("descricao", "")
        grupo = dados_ant["grupo"] or (dados_atu or {}).get("grupo", "")
        conn.execute("""
            INSERT INTO retiradas_terceiros
                (data_movimento, cooperado, codigo_produto, descricao, grupo,
                 qtd_anterior, qtd_atual, qtd_retirada, data_ref_anterior, registrado_em)
            VALUES (?,?,?,?,?,?,?,?,?,?)
        """, (
            data_movimento, cooperado, codigo, descricao, grupo,
            qtd_ant, qtd_atu, retirada, data_ref_anterior, now,
        ))
        registrados += 1
    return registrados


def upsert_materiais_terceiros(records: list, data_referencia: str) -> tuple[int, int, int]:
    """
    Substitui TODOS os registros da tabela pelos novos.
    Estratégia: DELETE tudo → INSERT tudo.
    Antes de apagar, compara os saldos anteriores com os novos e registra em
    `retiradas_terceiros` tudo que o cooperado retirou (saldo que diminuiu).
    Retorna (inseridos, removidos_anteriormente, retiradas_registradas).
    """
    if not records:
        return 0, 0, 0
    conn = get_db()
    now = datetime.now(tz=_BRT).strftime("%Y-%m-%d %H:%M:%S")

    # Captura docs atuais por cliente antes de apagar, para preservar "separado"
    # quando nenhum documento novo surgir para aquele cliente.
    docs_anteriores: dict[str, set] = {}
    try:
        for razao, doc in conn.execute(
            "SELECT razao_social, doc_origin FROM materiais_terceiros"
        ).fetchall():
            docs_anteriores.setdefault(razao, set()).add(doc)
    except Exception:
        pass

    # Snapshot dos saldos atuais (por cooperado + produto) para detectar
    # retiradas ao comparar com o relatório que está sendo importado.
    saldos_anteriores: dict = {}
    data_ref_anterior = ""
    try:
        saldos_anteriores = _agrupar_saldos_terceiros(conn.execute(
            "SELECT razao_social, codigo_produto, descricao, grupo, saldo, qtd_original"
            " FROM materiais_terceiros"
        ).fetchall())
        _row_ref = conn.execute(
            "SELECT data_referencia FROM materiais_terceiros"
            " WHERE COALESCE(data_referencia,'') != ''"
            " ORDER BY data_referencia DESC LIMIT 1"
        ).fetchone()
        if _row_ref:
            data_ref_anterior = _row_ref[0] or ""
    except Exception as _e_db:
        _avisar_erro_banco('saldos anteriores de materiais de terceiros', _e_db)
        saldos_anteriores = {}

    # Calcula docs novos por cliente a partir dos registros que serão inseridos
    docs_novos: dict[str, set] = {}
    for r in records:
        razao = r.get("razao_social", "")
        doc = r.get("doc_origin", "")
        if razao:
            docs_novos.setdefault(razao, set()).add(doc)

    saldos_novos = _agrupar_saldos_terceiros(
        (
            r.get("razao_social", ""), r.get("codigo_produto", ""),
            r.get("descricao", ""), r.get("grupo", ""), r.get("saldo", 0),
            r.get("qtd_original", 0),
        )
        for r in records
    )
    itens_material_novo = _itens_com_material_novo(saldos_anteriores, saldos_novos)
    clientes_material_novo = {cooperado for cooperado, _ in itens_material_novo}

    # Remove TODOS os registros anteriores (qualquer data de referência)
    cur = conn.execute("DELETE FROM materiais_terceiros")
    removidos = getattr(cur, "rowcount", 0) or 0

    # Reset seletivo, item a item: só o produto que ganhou material volta para
    # a fila de separação. O que o cooperado já tinha e continua igual segue
    # marcado como separado.
    for cooperado, produto in itens_material_novo:
        conn.execute(
            "DELETE FROM materiais_separacao_item"
            " WHERE razao_social = ? AND produto = ?",
            (cooperado, produto),
        )
    # Itens que sumiram do relatório não têm mais o que separar
    produtos_novos: dict[str, set] = {}
    for (cooperado, _cod), dados in saldos_novos.items():
        produtos_novos.setdefault(cooperado, set()).add(dados["descricao"])
    for cooperado, produto in conn.execute(
        "SELECT razao_social, produto FROM materiais_separacao_item"
    ).fetchall():
        if produto not in produtos_novos.get(cooperado, set()):
            conn.execute(
                "DELETE FROM materiais_separacao_item"
                " WHERE razao_social = ? AND produto = ?",
                (cooperado, produto),
            )

    # Espelho por cooperado (materiais_separacao): desmarca quem ganhou
    # documento novo ou material novo, e quem sumiu do relatório.
    clientes_separados = {
        r[0] for r in conn.execute(
            "SELECT razao_social FROM materiais_separacao WHERE separado = 1"
        ).fetchall()
    }
    for razao in clientes_separados:
        anteriores = docs_anteriores.get(razao, set())
        novos = docs_novos.get(razao, set())
        if (novos - anteriores) or razao in clientes_material_novo or razao not in docs_novos:
            conn.execute(
                "DELETE FROM materiais_separacao WHERE razao_social = ?", (razao,)
            )
    # Insere todos os registros novos
    for r in records:
        conn.execute("""
            INSERT INTO materiais_terceiros
                (codigo_produto, descricao, armazem, grupo, tipo, codigo_parceiro, loja,
                 razao_social, doc_origin, serie, dt_emissao,
                 qtd_original, qtd_entregue, saldo,
                 tm, data_lancto, data_referencia, created_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """, (
            r.get("codigo_produto", ""), r.get("descricao", ""), r.get("armazem", ""),
            r.get("grupo", ""), r.get("tipo", ""), r.get("codigo_parceiro", ""), r.get("loja", ""),
            r.get("razao_social", ""), r.get("doc_origin", ""), r.get("serie", ""),
            r.get("dt_emissao", ""), r.get("qtd_original", 0), r.get("qtd_entregue", 0),
            r.get("saldo", 0), r.get("tm", ""), r.get("data_lancto", ""),
            data_referencia, now,
        ))

    # Registra as retiradas (saldos que diminuíram em relação ao relatório anterior)
    data_mov = (data_referencia or "").strip() or datetime.now(tz=_BRT).strftime("%Y-%m-%d")
    try:
        retiradas = _registrar_retiradas_terceiros(
            conn, saldos_anteriores, saldos_novos, data_mov, data_ref_anterior
        )
    except Exception as e:
        logging.warning(f"Falha ao registrar retiradas de terceiros: {e}")
        retiradas = 0

    conn.commit()
    sync_db()
    get_materiais_terceiros.clear()
    get_materiais_cooperados.clear()
    get_materiais_grupos.clear()
    get_materiais_descricoes.clear()
    get_materiais_resumo.clear()
    get_materiais_separacao.clear()
    get_materiais_separacao_itens.clear()
    get_retiradas_terceiros.clear()
    get_retiradas_datas.clear()
    get_retiradas_recentes.clear()
    return len(records), removidos, retiradas


@st.cache_data(ttl=600)
def get_materiais_separacao() -> dict:
    """Retorna {razao_social: separado_em} dos parceiros já marcados como separados."""
    try:
        rows = get_db().execute(
            "SELECT razao_social, separado_em FROM materiais_separacao WHERE separado = 1"
        ).fetchall()
        return {r[0]: r[1] for r in rows}
    except Exception as _e_db:
        _avisar_erro_banco('materiais em separação', _e_db)
        return {}


@st.cache_data(ttl=600)
def get_materiais_separacao_itens() -> set:
    """Retorna {(razao_social, produto)} dos itens já separados."""
    try:
        rows = get_db().execute(
            "SELECT razao_social, produto FROM materiais_separacao_item"
            " WHERE separado = 1"
        ).fetchall()
        return {(r[0], r[1]) for r in rows}
    except Exception as _e_db:
        _avisar_erro_banco('itens em separação', _e_db)
        return set()


def cooperados_com_itens_pendentes(df, itens_separados: set) -> list:
    """Cooperados que ainda têm pelo menos um produto por separar."""
    if df is None or df.empty:
        return []
    pendentes = []
    for razao, df_coop in df.groupby("razao_social"):
        produtos = [p for p in df_coop["descricao"].dropna().unique().tolist() if p]
        if any((razao, produto) not in itens_separados for produto in produtos):
            pendentes.append(razao)
    return sorted(pendentes)


def _espelhar_separacao_cooperado(conn, razao_social: str, produtos) -> None:
    """Atualiza materiais_separacao: cooperado só fica separado com tudo pronto.

    A tabela por cooperado deixou de ser a fonte da verdade (agora é a por
    item), mas continua sendo mantida para quem lê o banco por fora.
    """
    produtos = [p for p in produtos if p]
    separados_do_cliente = {
        r[0] for r in conn.execute(
            "SELECT produto FROM materiais_separacao_item"
            " WHERE razao_social = ? AND separado = 1",
            (razao_social,),
        ).fetchall()
    }
    tudo_separado = bool(produtos) and all(p in separados_do_cliente for p in produtos)
    if tudo_separado:
        conn.execute(
            "INSERT OR REPLACE INTO materiais_separacao"
            " (razao_social, separado, separado_em) VALUES (?, 1, ?)",
            (razao_social, datetime.now(tz=_BRT).strftime("%Y-%m-%d %H:%M:%S")),
        )
    else:
        conn.execute(
            "DELETE FROM materiais_separacao WHERE razao_social = ?", (razao_social,)
        )


def set_materiais_separado_item(
    razao_social: str, produto: str, separado: bool, produtos_cooperado=None
) -> None:
    """Marca ou desmarca UM produto de um cooperado como já separado."""
    conn = get_db()
    if separado:
        conn.execute(
            "INSERT OR REPLACE INTO materiais_separacao_item"
            " (razao_social, produto, separado, separado_em) VALUES (?, ?, 1, ?)",
            (razao_social, produto,
             datetime.now(tz=_BRT).strftime("%Y-%m-%d %H:%M:%S")),
        )
    else:
        conn.execute(
            "DELETE FROM materiais_separacao_item"
            " WHERE razao_social = ? AND produto = ?",
            (razao_social, produto),
        )
    _espelhar_separacao_cooperado(conn, razao_social, produtos_cooperado or [])
    conn.commit()
    sync_db()
    get_materiais_separacao.clear()
    get_materiais_separacao_itens.clear()


def set_materiais_separado(razao_social: str, separado: bool, produtos=None) -> None:
    """Marca ou desmarca TODOS os produtos de um parceiro de uma vez."""
    conn = get_db()
    produtos = [p for p in (produtos or []) if p]
    now = datetime.now(tz=_BRT).strftime("%Y-%m-%d %H:%M:%S") if separado else ""
    if separado:
        for produto in produtos:
            conn.execute(
                "INSERT OR REPLACE INTO materiais_separacao_item"
                " (razao_social, produto, separado, separado_em) VALUES (?, ?, 1, ?)",
                (razao_social, produto, now),
            )
    else:
        for produto in produtos:
            conn.execute(
                "DELETE FROM materiais_separacao_item"
                " WHERE razao_social = ? AND produto = ?",
                (razao_social, produto),
            )
    _espelhar_separacao_cooperado(conn, razao_social, produtos)
    conn.commit()
    sync_db()
    get_materiais_separacao.clear()
    get_materiais_separacao_itens.clear()


def render_checkbox_separado(
    label: str, valor_banco: bool, key: str, ao_mudar,
    label_visibility: str = "visible", help: str | None = None,
) -> None:
    """Checkbox de separação mantido em sincronia com o banco.

    O Streamlit dá prioridade ao valor que já está na session_state sobre o
    `value=` passado ao widget. Sem o espelho abaixo, o "marcado" de antes
    vencia e re-separava sozinho o item que a importação de um relatório
    novo tinha acabado de desmarcar por ter recebido material novo.
    """
    espelho = f"_db_{key}"
    # `key not in session_state` cobre dois casos: sessão nova e — o que
    # importa aqui — o estado do widget descartado pelo Streamlit ao trocar de
    # aba, já que ele só guarda o valor de widgets renderizados no rerun
    # anterior. Sem isso o checkbox voltava desmarcado.
    if key not in st.session_state or st.session_state.get(espelho) != valor_banco:
        # Sessão nova, volta de outra aba, ou o banco mudou por fora
        # (nova importação): o widget acompanha o banco.
        st.session_state[key] = valor_banco
        st.session_state[espelho] = valor_banco

    def _ao_clicar() -> None:
        # on_change só dispara em clique de verdade — nunca em re-render —,
        # então nenhuma marcação é gravada por engano.
        novo_valor = bool(st.session_state.get(key))
        st.session_state[espelho] = novo_valor
        ao_mudar(novo_valor)

    st.checkbox(
        label, key=key, on_change=_ao_clicar,
        label_visibility=label_visibility, help=help,
    )


@st.cache_data(ttl=1800)
def get_materiais_terceiros(
    armazem: str | None = None,
    tipo: str | None = None,
    cooperado: str | None = None,
    grupos_excluir: tuple[str, ...] | None = None,
) -> pd.DataFrame:
    """Retorna DataFrame de materiais em poder de terceiros, com filtros opcionais."""
    cols = [
        "id", "codigo_produto", "descricao", "armazem", "grupo", "tipo", "codigo_parceiro",
        "loja", "razao_social", "doc_origin", "serie", "dt_emissao",
        "qtd_original", "qtd_entregue", "saldo", "tm", "data_lancto", "data_referencia",
    ]
    try:
        where_clauses = []
        params: list = []
        if armazem:
            where_clauses.append("armazem = ?")
            params.append(armazem)
        if tipo:
            where_clauses.append("tipo = ?")
            params.append(tipo)
        if cooperado:
            where_clauses.append("razao_social = ?")
            params.append(cooperado)
        if grupos_excluir:
            placeholders = ",".join("?" * len(grupos_excluir))
            where_clauses.append(f"UPPER(COALESCE(grupo,'')) NOT IN ({placeholders})")
            params.extend(g.upper() for g in grupos_excluir)
        where = ("WHERE " + " AND ".join(where_clauses)) if where_clauses else ""
        rows = get_db().execute(
            f"SELECT id, codigo_produto, descricao, armazem, grupo, tipo, codigo_parceiro,"
            f" loja, razao_social, doc_origin, serie, dt_emissao,"
            f" qtd_original, qtd_entregue, saldo, tm, data_lancto, data_referencia"
            f" FROM materiais_terceiros {where} ORDER BY razao_social, descricao",
            params,
        ).fetchall()
        return pd.DataFrame(rows, columns=cols)
    except Exception as _e_db:
        _avisar_erro_banco('materiais de terceiros', _e_db)
        return pd.DataFrame(columns=cols)


@st.cache_data(ttl=1800)
def get_materiais_cooperados() -> list:
    """Retorna lista ordenada de razões sociais distintas em materiais_terceiros."""
    try:
        rows = get_db().execute(
            "SELECT DISTINCT razao_social FROM materiais_terceiros"
            " WHERE razao_social IS NOT NULL AND razao_social != ''"
            " ORDER BY razao_social"
        ).fetchall()
        return [r[0] for r in rows]
    except Exception as _e_db:
        _avisar_erro_banco('cooperados (materiais de terceiros)', _e_db)
        return []


@st.cache_data(ttl=1800)
def get_materiais_grupos() -> list:
    """Retorna lista ordenada de grupos distintos em materiais_terceiros."""
    try:
        rows = get_db().execute(
            "SELECT DISTINCT UPPER(COALESCE(grupo,'')) FROM materiais_terceiros"
            " WHERE grupo IS NOT NULL AND grupo != ''"
            " ORDER BY 1"
        ).fetchall()
        return [r[0] for r in rows]
    except Exception as _e_db:
        _avisar_erro_banco('grupos (materiais de terceiros)', _e_db)
        return []


@st.cache_data(ttl=1800)
def get_materiais_descricoes() -> list:
    """Retorna lista ordenada de descrições distintas em materiais_terceiros."""
    try:
        rows = get_db().execute(
            "SELECT DISTINCT descricao FROM materiais_terceiros"
            " WHERE descricao IS NOT NULL AND descricao != ''"
            " ORDER BY descricao"
        ).fetchall()
        return [r[0] for r in rows]
    except Exception as _e_db:
        _avisar_erro_banco('descrições (materiais de terceiros)', _e_db)
        return []


@st.cache_data(ttl=120)
def get_materiais_descricoes_por_cooperado(cooperado: str) -> list:
    """Retorna lista de descrições do cooperado específico em materiais_terceiros."""
    try:
        rows = get_db().execute(
            "SELECT DISTINCT descricao FROM materiais_terceiros"
            " WHERE descricao IS NOT NULL AND descricao != ''"
            " AND razao_social = ?"
            " ORDER BY descricao",
            (cooperado,)
        ).fetchall()
        return [r[0] for r in rows]
    except Exception as _e_db:
        _avisar_erro_banco('descrições por cooperado', _e_db)
        return []


def gerar_imagem_resumo_matr(parceiro: str, df_resumo, data_ref: str) -> bytes:
    """Gera imagem PNG da tabela de resumo de materiais de um cooperado."""
    from PIL import Image as PilImage, ImageDraw, ImageFont

    _FONT_DIR = "/usr/share/fonts/truetype/dejavu/"
    _FONT_REGULAR = _FONT_DIR + "DejaVuSans.ttf"
    _FONT_BOLD    = _FONT_DIR + "DejaVuSans-Bold.ttf"

    def _font(bold: bool = False, size: int = 14):
        try:
            return ImageFont.truetype(_FONT_BOLD if bold else _FONT_REGULAR, size)
        except Exception:
            return ImageFont.load_default()

    W = 960
    MARGIN = 28
    ROW_H = 36
    HEADER_H = 108
    COL_PROD_X = MARGIN
    COL_PROD_W = 500
    COL_LIN_X = COL_PROD_X + COL_PROD_W + 10
    COL_LIN_W = 220
    COL_TOT_X = COL_LIN_X + COL_LIN_W + 10
    TH_H = 34  # table-header height

    n_rows = len(df_resumo)
    total_h = HEADER_H + TH_H + n_rows * ROW_H + 52

    img = PilImage.new("RGB", (W, total_h), (255, 255, 255))
    draw = ImageDraw.Draw(img)

    # ── Faixa de cabeçalho ─────────────────────────────────────────
    draw.rectangle([0, 0, W, HEADER_H], fill=(15, 23, 42))
    draw.text((MARGIN, 16), "CAMDA — Materiais em Poder de Terceiros", fill=(147, 197, 253), font=_font(True, 17))
    draw.text((MARGIN, 46), parceiro, fill=(224, 230, 237), font=_font(True, 20))
    draw.text((MARGIN, 82), f"Emitido em: {data_ref}", fill=(100, 116, 139), font=_font(False, 12))

    # ── Cabeçalho da tabela ─────────────────────────────────────────
    y_th = HEADER_H
    draw.rectangle([0, y_th, W, y_th + TH_H], fill=(30, 41, 59))
    draw.text((COL_PROD_X, y_th + 9), "PRODUTO", fill=(148, 163, 184), font=_font(True, 12))
    draw.text((COL_LIN_X,  y_th + 9), "LINHAS (SALDO)",  fill=(148, 163, 184), font=_font(True, 12))
    draw.text((COL_TOT_X,  y_th + 9), "TOTAL",           fill=(148, 163, 184), font=_font(True, 12))

    # ── Linhas da tabela ────────────────────────────────────────────
    y = HEADER_H + TH_H
    for i, (_, row) in enumerate(df_resumo.iterrows()):
        bg = (255, 255, 255) if i % 2 == 0 else (248, 250, 252)
        draw.rectangle([0, y, W, y + ROW_H - 1], fill=bg)

        prod_txt = str(row["descricao"])
        # trunca produto se for muito longo
        f_prod = _font(False, 13)
        while prod_txt and draw.textlength(prod_txt, font=f_prod) > COL_PROD_W - 8:
            prod_txt = prod_txt[:-1]
        if prod_txt != str(row["descricao"]):
            prod_txt = prod_txt[:-1] + "…"

        lin_txt = str(row["linhas"])
        f_lin = _font(False, 11)
        while lin_txt and draw.textlength(lin_txt, font=f_lin) > COL_LIN_W - 4:
            lin_txt = lin_txt[:-1]
        if lin_txt != str(row["linhas"]):
            lin_txt = lin_txt[:-1] + "…"

        tot_str = f"{int(row['total']):,} un.".replace(",", ".")

        draw.text((COL_PROD_X, y + 10), prod_txt,  fill=(15, 23, 42),    font=f_prod)
        draw.text((COL_LIN_X,  y + 11), lin_txt,   fill=(100, 116, 139), font=f_lin)
        draw.text((COL_TOT_X,  y + 10), tot_str,   fill=(185, 28, 28),   font=_font(True, 13))

        y += ROW_H

    # ── Separador e rodapé ──────────────────────────────────────────
    draw.rectangle([0, y, W, y + 2], fill=(226, 232, 240))
    total_geral = int(df_resumo["total"].sum())
    rodape = f"Total geral: {total_geral:,} un. · {n_rows} produto(s)".replace(",", ".")
    draw.text((MARGIN, y + 12), rodape, fill=(51, 65, 85), font=_font(True, 13))

    buf = io.BytesIO()
    img.save(buf, format="PNG", dpi=(150, 150))
    return buf.getvalue()


@st.cache_data(ttl=1800)
def get_materiais_resumo() -> dict:
    """Retorna dict com totalizadores: parceiros, itens, saldo_total."""
    try:
        row = get_db().execute("""
            SELECT
                COUNT(DISTINCT razao_social) AS parceiros,
                COUNT(*)                     AS itens,
                SUM(saldo)                   AS saldo_total
            FROM materiais_terceiros
        """).fetchone()
        return {
            "parceiros": row[0] or 0,
            "itens": row[1] or 0,
            "saldo_total": row[2] or 0.0,
        }
    except Exception:
        return {"parceiros": 0, "itens": 0, "saldo_total": 0.0}


@st.cache_data(ttl=1800)
def get_retiradas_terceiros(
    data_movimento: str | None = None,
    cooperado: str | None = None,
    grupos_excluir: tuple[str, ...] | None = None,
) -> pd.DataFrame:
    """Retorna as retiradas registradas, opcionalmente filtradas por dia/cooperado."""
    cols = [
        "id", "data_movimento", "cooperado", "codigo_produto", "descricao",
        "grupo", "qtd_anterior", "qtd_atual", "qtd_retirada",
        "data_ref_anterior", "registrado_em",
    ]
    try:
        where_clauses: list[str] = []
        params: list = []
        if data_movimento:
            where_clauses.append("data_movimento = ?")
            params.append(data_movimento)
        if cooperado:
            where_clauses.append("cooperado = ?")
            params.append(cooperado)
        if grupos_excluir:
            placeholders = ",".join("?" * len(grupos_excluir))
            where_clauses.append(f"UPPER(COALESCE(grupo,'')) NOT IN ({placeholders})")
            params.extend(g.upper() for g in grupos_excluir)
        where = ("WHERE " + " AND ".join(where_clauses)) if where_clauses else ""
        rows = get_db().execute(
            f"SELECT id, data_movimento, cooperado, codigo_produto, descricao,"
            f" grupo, qtd_anterior, qtd_atual, qtd_retirada,"
            f" data_ref_anterior, registrado_em"
            f" FROM retiradas_terceiros {where}"
            f" ORDER BY data_movimento DESC, cooperado, descricao",
            params,
        ).fetchall()
        return pd.DataFrame(rows, columns=cols)
    except Exception as _e_db:
        _avisar_erro_banco('retiradas de terceiros', _e_db)
        return pd.DataFrame(columns=cols)


@st.cache_data(ttl=120)
def get_retiradas_mes(
    ano_mes: str,
    grupos_excluir: tuple[str, ...] | None = None,
) -> pd.DataFrame:
    """Retorna as retiradas de um mês inteiro (ano_mes no formato 'YYYY-MM')."""
    cols = [
        "id", "data_movimento", "cooperado", "codigo_produto", "descricao",
        "grupo", "qtd_anterior", "qtd_atual", "qtd_retirada",
        "data_ref_anterior", "registrado_em",
    ]
    try:
        where_clauses: list[str] = ["strftime('%Y-%m', data_movimento) = ?"]
        params: list = [ano_mes]
        if grupos_excluir:
            placeholders = ",".join("?" * len(grupos_excluir))
            where_clauses.append(f"UPPER(COALESCE(grupo,'')) NOT IN ({placeholders})")
            params.extend(g.upper() for g in grupos_excluir)
        where = "WHERE " + " AND ".join(where_clauses)
        rows = get_db().execute(
            f"SELECT id, data_movimento, cooperado, codigo_produto, descricao,"
            f" grupo, qtd_anterior, qtd_atual, qtd_retirada,"
            f" data_ref_anterior, registrado_em"
            f" FROM retiradas_terceiros {where}"
            f" ORDER BY data_movimento DESC, cooperado, descricao",
            params,
        ).fetchall()
        return pd.DataFrame(rows, columns=cols)
    except Exception as _e_db:
        _avisar_erro_banco('retiradas do mês', _e_db)
        return pd.DataFrame(columns=cols)


@st.cache_data(ttl=1800)
def get_retiradas_datas() -> list:
    """Retorna as datas (YYYY-MM-DD) que possuem retiradas registradas, mais recente primeiro."""
    try:
        rows = get_db().execute(
            "SELECT DISTINCT data_movimento FROM retiradas_terceiros"
            " WHERE COALESCE(data_movimento,'') != ''"
            " ORDER BY data_movimento DESC"
        ).fetchall()
        return [r[0] for r in rows]
    except Exception as _e_db:
        _avisar_erro_banco('datas de retirada', _e_db)
        return []


@st.cache_data(ttl=1800)
def get_retiradas_recentes(horas: int = 24) -> list:
    """Retorna as retiradas registradas nas últimas `horas`, agrupadas por cooperado.

    Alimenta o aviso do header, que some sozinho quando a última importação
    passa de 24h — o registro em si continua no histórico da aba Estocados.
    """
    try:
        corte = (
            datetime.now(tz=_BRT) - timedelta(hours=horas)
        ).strftime("%Y-%m-%d %H:%M:%S")
        rows = get_db().execute(
            "SELECT cooperado, COUNT(*), SUM(qtd_retirada), MAX(data_movimento)"
            " FROM retiradas_terceiros WHERE COALESCE(registrado_em,'') >= ?"
            " GROUP BY cooperado ORDER BY SUM(qtd_retirada) DESC",
            (corte,),
        ).fetchall()
        return [
            {
                "cooperado": r[0],
                "produtos": r[1] or 0,
                "qtd": float(r[2] or 0),
                "data_movimento": r[3] or "",
            }
            for r in rows
        ]
    except Exception as _e_db:
        _avisar_erro_banco('retiradas recentes', _e_db)
        return []


def delete_retiradas_por_data(data_movimento: str) -> bool:
    """Remove todas as retiradas registradas em um dia (para refazer a comparação)."""
    try:
        conn = get_db()
        conn.execute(
            "DELETE FROM retiradas_terceiros WHERE data_movimento = ?",
            (data_movimento,),
        )
        conn.commit()
        sync_db()
        get_retiradas_terceiros.clear()
        get_retiradas_datas.clear()
        get_retiradas_recentes.clear()
        return True
    except Exception:
        return False


def delete_materiais_por_referencia(data_referencia: str) -> bool:
    """Remove todos os registros de uma data de referência (para reimportação)."""
    try:
        conn = get_db()
        conn.execute(
            "DELETE FROM materiais_terceiros WHERE data_referencia = ?",
            (data_referencia,),
        )
        conn.commit()
        sync_db()
        return True
    except Exception:
        return False


def search_by_principio_ativo(search_term: str, df_pa: pd.DataFrame) -> set:
    """Retorna set de nomes de produtos que contêm o princípio ativo buscado."""
    if df_pa.empty:
        return set()
    mask = df_pa["principio_ativo"].str.contains(search_term, case=False, na=False, regex=False)
    return set(df_pa.loc[mask, "produto"].str.upper())


@st.cache_data(ttl=3600)
def carregar_mapa_produtos_camda() -> dict:
    """
    Lê produtos_CAMDA.xlsx (abas Herbicidas, Inseticidas e Acaricidas, Fungicidas)
    e retorna dict {NOME_PRODUTO_UPPER: principio_ativo}.
    """
    caminho = "produtos_CAMDA.xlsx"
    if not os.path.exists(caminho):
        return {}
    try:
        xls = pd.ExcelFile(caminho)
        frames = []
        for aba in ["Herbicidas", "Inseticidas e Acaricidas", "Fungicidas"]:
            if aba not in xls.sheet_names:
                continue
            df = pd.read_excel(xls, sheet_name=aba)
            col_prod, col_pa = None, None
            for c in df.columns:
                cu = str(c).strip().upper()
                if cu == "PRODUTO":
                    col_prod = c
                elif "PRINC" in cu or "ATIVO" in cu:
                    col_pa = c
            if col_prod and col_pa:
                frames.append(
                    df[[col_prod, col_pa]].rename(
                        columns={col_prod: "Produto", col_pa: "Principio_Ativo"}
                    )
                )
        if not frames:
            return {}
        catalogo = pd.concat(frames, ignore_index=True)
        return {
            str(r["Produto"]).strip().upper(): str(r["Principio_Ativo"]).strip()
            for _, r in catalogo.iterrows()
            if str(r["Produto"]).strip().upper() not in ("NAN", "NONE", "")
            and str(r["Principio_Ativo"]).strip().upper() not in ("NAN", "NONE", "")
        }
    except Exception:
        return {}


_PA_PALETTE = [
    "#4CC38A", "#7B9BFF", "#FFB020", "#FFB020", "#B69CFF",
    "#F472B6", "#4CC38A", "#FFB020", "#7B9BFF", "#E879F9",
    "#FFB020", "#3CCFBF",
]


# Sementes vêm como "SEM SOJA NEO790 IPRO TSI FTZ DUO BAG 5ML": o "5ML" é a dose
# do tratamento de semente (TSI), não o tamanho da embalagem — a embalagem é o
# bag. Nome começando com "SEM " ou com a palavra BAG = semente. A mesma regra
# está no MCP (camda-mcp, `ehSemente` em src/pa.ts) — mude os dois juntos.
# BAG sozinho não basta: adubo também vem em bag ("ADUBO Q.FORMULA 04-30-10
# BAG"). Por isso BAG só vale quando o nome não é de outra categoria conhecida
# (_CLASSIFY_RULES: adubo, defensivo, óleo, adjuvante, medicamento).
_RE_SEMENTE_PREFIXO = re.compile(r'^\s*SEM\s')
_RE_BAG = re.compile(r'\bBAGS?\b')


def eh_semente(nome_produto: str) -> bool:
    """True para semente: nome começa com "SEM ", ou tem BAG e não é de outra
    categoria conhecida pelo nome."""
    n = str(nome_produto or "").upper()
    if _RE_SEMENTE_PREFIXO.search(n):
        return True
    if not _RE_BAG.search(n):
        return False
    return not any(kw in n for cat, kws in _CLASSIFY_RULES if cat != "SEMENTES" for kw in kws)


def extrair_litros(nome_produto: str):
    """Extrai o volume em litros a partir do nome do produto.

    Suporta padrões como: 5L, 20L, 200L, 1L, 500ML, 250ML, 1,5L, etc.
    Retorna float com o volume em litros, ou None se não encontrado.
    Semente (embalagem = bag) devolve None: o "5ML" do nome é do tratamento.
    """
    if eh_semente(nome_produto):
        return None
    nome = str(nome_produto).upper()
    ml = re.search(r'(\d+(?:[.,]\d+)?)\s*ML\b', nome)
    if ml:
        return float(ml.group(1).replace(',', '.')) / 1000
    litros = re.search(r'(\d+(?:[.,]\d+)?)\s*L\b', nome)
    if litros:
        return float(litros.group(1).replace(',', '.'))
    return None


def extrair_kg(nome_produto: str):
    """Extrai o peso em kg a partir do nome do produto.

    Suporta padrões como: 5KG, 20KG, 500G, 1,5KG, etc.
    Retorna float com o peso em kg, ou None se não encontrado.
    Semente (embalagem = bag) devolve None.
    """
    if eh_semente(nome_produto):
        return None
    nome = str(nome_produto).upper()
    kg_m = re.search(r'(\d+(?:[.,]\d+)?)\s*KG\b', nome)
    if kg_m:
        return float(kg_m.group(1).replace(',', '.'))
    g_m = re.search(r'(\d+(?:[.,]\d+)?)\s*G\b', nome)
    if g_m:
        return float(g_m.group(1).replace(',', '.')) / 1000
    return None


def _fmt_volume(total_litros, total_kg, total_units) -> str:
    """Formata o volume combinado de um P.A.: '8060L + 190kg', '8060L', '190kg' ou '38 un.*'."""
    parts = []
    if pd.notna(total_litros) and total_litros > 0:
        parts.append(f"{int(total_litros):,} L".replace(",", "."))
    if pd.notna(total_kg) and total_kg > 0:
        kg_val = total_kg
        parts.append(f"{int(kg_val):,} kg".replace(",", ".") if kg_val >= 1 else f"{kg_val:.1f} kg")
    return " + ".join(parts) if parts else f"{int(total_units)} un.*"


def _exigir_senha_edicao(kp: str) -> bool:
    """True se a edição está liberada; senão pede a senha de edição ali mesmo
    (a mesma do 📤 Upload de Planilha — gravar P.A. altera o banco compartilhado)."""
    if st.session_state.get("admin_unlocked"):
        return True
    st.caption("🔒 Digite a senha de edição para gravar.")
    c_pwd, c_btn = st.columns([3, 1])
    with c_pwd:
        pwd = st.text_input("Senha edição", type="password", placeholder="🔑 Senha de edição",
                            label_visibility="collapsed", key=f"{kp}_pwd")
    with c_btn:
        if st.button("🔓 Entrar", type="primary", key=f"{kp}_pwd_btn", use_container_width=True):
            if _senha_confere(pwd, EDIT_PASSWORD):
                st.session_state.admin_unlocked = True
                st.rerun()
            elif not EDIT_PASSWORD:
                st.error("⚠️ Senha de edição não configurada. Defina **CAMDA_EDIT_PASSWORD** nos Secrets do app.")
            else:
                st.error("❌ Senha incorreta")
    return False


def get_pa_automaticos_suspeitos() -> list:
    """Linhas de `principios_ativos` gravadas pela busca automática (categoria
    vazia) cujo P.A. não se sustenta pelo critério atual.

    Antes, o auto-cache gravava no banco o P.A. achado por SEMELHANÇA de nome, e o
    palpite virava cadastro exato (ex.: "AMOX JA INJETAVEL FRASCO" → Doramectina,
    só porque o Dectomax termina igual). Aqui cada linha automática é refeita
    contra o catálogo + os cadastros manuais (categoria preenchida); o que não
    bate volta como suspeito. Só lê — quem remove é o usuário."""
    rows = get_db().execute("SELECT produto, principio_ativo, categoria FROM principios_ativos").fetchall()
    auto = [(str(r[0]).strip().upper(), str(r[1]).strip()) for r in rows if not str(r[2] or "").strip()]
    if not auto:
        return []
    confiaveis = {**carregar_mapa_produtos_camda(),
                  **{str(r[0]).strip().upper(): str(r[1]).strip() for r in rows if str(r[2] or "").strip()}}
    idx = _build_pa_lookup(confiaveis) if confiaveis else None
    suspeitos = []
    for prod, pa in auto:
        novo = _lookup_pa_from_index(prod, *idx) if idx else ""
        if _pnorm(novo) != _pnorm(pa):
            suspeitos.append({"produto": prod, "pa_salvo": pa, "pa_criterio": novo})
    return suspeitos


def remover_pa_automaticos(produtos: list) -> int:
    """Apaga linhas automáticas (categoria vazia) de `principios_ativos`; os
    produtos voltam a "sem P.A." para serem mapeados. Nunca toca cadastro manual."""
    n = 0
    try:
        conn = get_db()
        for prod in produtos:
            conn.execute(
                "DELETE FROM principios_ativos WHERE produto = ? AND (categoria IS NULL OR TRIM(categoria) = '')",
                (str(prod).strip().upper(),),
            )
            n += 1
        conn.commit()
        sync_db()
        get_principios_ativos.clear()
        get_pa_count.clear()
        get_produtos_sem_principio_ativo.clear()
    except Exception:
        return 0
    return n


def _render_pa_revisao(kp: str) -> None:
    """Lista os P.A.s gravados por semelhança que o critério atual não confirma."""
    _slot = st.empty()  # slot fixo p/ a confirmação (ver _render_pa_mapper)
    _flash = st.session_state.pop(f"{kp}_flash", None)
    if _flash:
        _slot.success(_flash)
    with st.expander("🧹 Revisar P.A.s gravados automaticamente", expanded=False):
        st.caption(
            "Produtos que ganharam P.A. por **semelhança de nome** e que o critério atual "
            "não confirma (ex.: *Amox JA → Doramectina*). Nada é apagado sem você marcar."
        )
        if not _exigir_senha_edicao(f"{kp}_pwd"):
            return
        if st.button("🔎 Analisar", key=f"{kp}_run"):
            st.session_state[f"{kp}_res"] = get_pa_automaticos_suspeitos()
        res = st.session_state.get(f"{kp}_res")
        if res is None:
            return
        if not res:
            st.success("Nenhum suspeito. ✅")
            return
        st.warning(f"{len(res)} suspeito(s). Confira antes de remover.")
        st.dataframe(
            pd.DataFrame(res).rename(columns={
                "produto": "Produto", "pa_salvo": "P.A. gravado",
                "pa_criterio": "P.A. pelo critério atual",
            }),
            hide_index=True, use_container_width=True,
        )
        todos = st.checkbox(f"Remover todos os {len(res)}", key=f"{kp}_all")
        nomes = [r["produto"] for r in res]
        marcados = nomes if todos else st.multiselect(
            "Remover estes", nomes, key=f"{kp}_sel", placeholder="Escolha os produtos…",
        )
        if st.button(f"🗑️ Remover {len(marcados)} selecionado(s)", type="primary",
                     disabled=not marcados, key=f"{kp}_del"):
            n = remover_pa_automaticos(marcados)
            st.session_state.pop(f"{kp}_res", None)
            if n:
                st.session_state[f"{kp}_flash"] = f"✅ {n} P.A. removido(s). Mapeie-os pelo 🔍 acima."
                st.rerun()
            else:
                st.error("Não foi possível remover. Tente novamente.")


def _buscar_produtos_estoque(query: str, nomes: list, limite: int = 40) -> list:
    """Busca inteligente de produtos do estoque: sem acento/caixa, por palavras em
    qualquer ordem e tolerante a erro de digitação (ex.: 'karate' acha 'KARATÊ ZEON')."""
    tokens = _pnorm(query or "").split()
    if not tokens:
        return []
    norm = {n: _pnorm(str(n)) for n in nomes}
    vocab = sorted({w for v in norm.values() for w in re.split(r"[^A-Z0-9]+", v) if len(w) >= 3})
    grupos = []
    for t in tokens:
        alts = {t}
        if len(t) >= 4 and not any(t in v for v in norm.values()):
            alts.update(_gcm(t, vocab, n=3, cutoff=0.75))
        grupos.append(alts)
    achados = []
    for n, v in norm.items():
        if all(any(a in v for a in alts) for alts in grupos):
            pos = min(v.find(a) for alts in grupos for a in alts if a in v)
            achados.append((pos, len(v), str(n)))
    achados.sort()
    return [n for _, _, n in achados[:limite]]


def _render_pa_mapper(df_mestre: pd.DataFrame, mapa_combinado: dict, kp: str) -> None:
    """Busca um produto do estoque e define/corrige o princípio ativo dele."""
    if df_mestre is None or df_mestre.empty:
        return
    df_todos = (
        df_mestre[["produto", "categoria", "qtd_sistema"]]
        .rename(columns={"qtd_sistema": "quantidade"})
        .sort_values("produto").drop_duplicates("produto").reset_index(drop=True)
    )
    if mapa_combinado:
        idx = _build_pa_lookup(mapa_combinado)
        def _atual(nome: str) -> str:
            return _lookup_pa_from_index(nome, *idx) or ""
        def _sugerir(nome: str) -> tuple:
            return _sugerir_pa_por_semelhanca(nome, idx)
        pa_opcoes = sorted(set(mapa_combinado.values()))
    else:
        def _atual(nome: str) -> str: return ""
        def _sugerir(nome: str) -> tuple: return "", ""
        pa_opcoes = []

    nomes = df_todos["produto"].tolist()
    n_sem = sum(1 for n in nomes if not _atual(str(n)))
    # Confirmação fora do expander (após o st.rerun() ele volta fechado) e num slot
    # que existe SEMPRE: mensagem que aparece/some desloca os elementos e o
    # Streamlit fecha os expanders.
    _slot = st.empty()
    _flash = st.session_state.pop(f"{kp}_flash", None)
    if _flash:
        _slot.success(_flash)
    with st.expander(f"🔍 Mapear / corrigir P.A. de um produto ({n_sem} sem mapeamento)", expanded=False):
        st.caption("Digite parte do nome (ex.: **karate**) — acha mesmo sem acento, fora de ordem ou com erro de digitação.")
        if not _exigir_senha_edicao(f"{kp}_pwd"):
            return
        busca = st.text_input("Buscar produto do estoque", key=f"{kp}_busca",
                              placeholder="Ex.: karate, glifosato 20L…")
        if busca.strip():
            achados = _buscar_produtos_estoque(busca, nomes)
        else:
            achados = [str(n) for n in nomes if not _atual(str(n))][:40]
            st.caption("Sem busca: mostrando produtos **ainda sem P.A.**")
        if not achados:
            st.warning("Nenhum produto do estoque encontrado com esse termo.")
            return
        prod = st.selectbox(
            "Produto", achados, key=f"{kp}_prod",
            format_func=lambda n: f"{n}  —  " + (("✅ " + _atual(n)) if _atual(n) else "⚠️ sem P.A."),
        )
        row = df_todos[df_todos["produto"] == prod].iloc[0]
        cat = str(row["categoria"])
        pa_cur = _atual(prod)
        if pa_cur:
            st.caption(f"Qtd: **{int(row['quantidade'])} un.** — P.A. atual: ✅ *{pa_cur}* — salve para corrigir.")
        else:
            st.caption(f"Qtd: **{int(row['quantidade'])} un.** — Sem P.A. mapeado.")
        # A sugestão NÃO vem pré-selecionada: um Salvar distraído gravaria o P.A. do
        # produto parecido. Ela fica em 2º na lista e o usuário tem de escolher.
        pa_sug, origem_sug = ("", "") if pa_cur else _sugerir(prod)
        if pa_sug:
            st.caption(f"💡 Parecido com **{origem_sug}**, que é *{pa_sug}*. "
                       "Confirmar: se for o mesmo, escolha na lista (2ª opção) e salve.")
        NOVO = "➕ Digitar novo P.A…"
        ESCOLHA = "— escolha o P.A. —"
        lista = ([pa_cur or ESCOLHA] + ([pa_sug] if pa_sug else [])
                 + [p for p in pa_opcoes if p not in (pa_cur, pa_sug)] + [NOVO])
        pa_sel = st.selectbox(
            "Princípio Ativo", lista, key=f"{kp}_pa_{prod}",
            help="Escolha da lista (a sugestão, quando há, é a 2ª opção) ou '➕ Digitar novo' para um P.A. inédito.",
        )
        pa_final = pa_sel
        if pa_sel == NOVO:
            pa_final = st.text_input("Novo Princípio Ativo", key=f"{kp}_novo",
                                     placeholder="Ex.: Lambda-cialotrina")
        if st.button("💾 Salvar P.A.", type="primary", use_container_width=True, key=f"{kp}_save"):
            if prod and pa_final and pa_final.strip() and pa_final not in (NOVO, ESCOLHA):
                if upsert_principio_ativo(prod, pa_final.strip(), cat):
                    st.session_state[f"{kp}_flash"] = f"✅ **{prod}** → *{pa_final.strip()}*"
                    st.rerun()
                else:
                    st.error("Erro ao salvar. Tente novamente.")
            else:
                st.warning("Escolha o produto e informe o Princípio Ativo antes de salvar.")


def build_principios_ativos_tab(df_mestre: pd.DataFrame, df_pa: pd.DataFrame):
    """Constrói a aba Princípios Ativos — visual fiel ao componente React."""
    if df_mestre.empty:
        st.info("Carregue o estoque mestre para visualizar os dados por princípio ativo.")
        return

    # Remover registros AUTO_ duplicados: se um produto tem código real E código AUTO_,
    # mantém apenas o real. AUTO_ são artefatos de import sem código e não devem
    # duplicar produtos que já foram corretamente importados com código real.
    # Também cobre casos onde o nome AUTO_ tem prefixo de código embutido,
    # ex: "US33936 - REGULADOR CRESCIMENTO ETHREL 720 20L" → limpa para
    # "REGULADOR CRESCIMENTO ETHREL 720 20L" antes de comparar.
    _RE_STRIP_COD_PA = re.compile(r"^\s*[A-Z0-9\-]{3,20}\s*[-–]\s*(.+)$", re.IGNORECASE)

    def _nome_limpo_pa(nome: str) -> str:
        s = str(nome).strip()
        m = _RE_STRIP_COD_PA.match(s)
        return m.group(1).strip().upper() if m else s.upper()

    _auto_mask = df_mestre["codigo"].str.startswith("AUTO_", na=False)
    if _auto_mask.any():
        _prodnames_com_codigo_real = set(
            df_mestre.loc[~_auto_mask, "produto"].str.strip().str.upper()
        )
        _remover = _auto_mask & df_mestre["produto"].apply(
            lambda n: _nome_limpo_pa(n) in _prodnames_com_codigo_real
                      or str(n).strip().upper() in _prodnames_com_codigo_real
        )
        if _remover.any():
            df_mestre = df_mestre[~_remover].copy()

    # ── 1. Montar mapa produto → principio_ativo ────────────────────────────
    mapa_db: dict = {}
    if not df_pa.empty:
        for _, row in df_pa.iterrows():
            mapa_db[str(row["produto"]).strip().upper()] = str(row["principio_ativo"]).strip()

    mapa_excel = carregar_mapa_produtos_camda()
    mapa_combinado = {**mapa_excel, **mapa_db}

    _render_pa_mapper(df_mestre, mapa_combinado, "pa_tab_map")
    _render_pa_revisao("pa_tab_rev")

    if not mapa_combinado:
        st.warning(
            "Nenhum mapeamento de princípios ativos encontrado. "
            "Coloque **produtos_CAMDA.xlsx** na raiz do projeto "
            "ou faça upload via '🧬 Base de Princípios Ativos' no painel lateral."
        )
        return

    # ── 2. Enriquecer estoque com P.A. (match multi-etapa) ──────────────────
    _idx = _build_pa_lookup(mapa_combinado)
    _cat_n, _cat_ns, _cat_n_keys, _cat_ns_keys = _idx[1], _idx[2], _idx[3], _idx[4]

    def _lookup_pa(nome: str) -> str:
        pa = _lookup_pa_from_index(nome, *_idx)
        return pa if pa else "Não identificado"

    registros = []
    for _, row in df_mestre.iterrows():
        pa = _lookup_pa(str(row["produto"]))
        qtd = max(float(row.get("qtd_sistema", 0) or 0), 0)
        litros_emb = extrair_litros(str(row["produto"]))
        kg_emb = extrair_kg(str(row["produto"])) if litros_emb is None else None
        vol_litros = qtd * litros_emb if litros_emb is not None else None
        vol_kg = qtd * kg_emb if kg_emb is not None else None
        registros.append({
            "codigo": row.get("codigo", ""),
            "produto": row["produto"],
            "principio_ativo": pa,
            "quantidade": qtd,
            "litros_emb": litros_emb,
            "volume_litros": vol_litros,
            "kg_emb": kg_emb,
            "volume_kg": vol_kg,
            "has_vol": litros_emb is not None or kg_emb is not None,
            "categoria": row.get("categoria", ""),
        })

    df_enr = pd.DataFrame(registros)

    # ── 3. Agregar por P.A. ─────────────────────────────────────────────────
    df_agg = (
        df_enr.groupby("principio_ativo")
        .agg(
            total=("quantidade", "sum"),
            total_litros=("volume_litros", lambda x: x.sum(min_count=1)),
            total_kg=("volume_kg", lambda x: x.sum(min_count=1)),
            n_produtos=("produto", "count"),
            n_sem_vol=("has_vol", lambda x: (~x).sum()),
        )
        .reset_index()
    )
    # Chave de ordenação: soma total_litros + total_kg do mesmo princípio ativo.
    # Assim, um PA com 1.680 L + 1.000 kg soma 2.680 e concorre com PAs que têm
    # apenas litros ou apenas kg. Fallback para unidades quando ambos são zero/NaN.
    df_agg["_sort_key"] = df_agg.apply(
        lambda r: (
            (r["total_litros"] if pd.notna(r["total_litros"]) and r["total_litros"] > 0 else 0)
            + (r["total_kg"] if pd.notna(r["total_kg"]) and r["total_kg"] > 0 else 0)
        ) or r["total"],
        axis=1,
    )
    df_agg = df_agg.sort_values("_sort_key", ascending=False).drop(columns=["_sort_key"])

    df_id = df_agg[df_agg["principio_ativo"] != "Não identificado"]
    n_nao_id = int((df_enr["principio_ativo"] == "Não identificado").sum())

    total_pa    = int(df_id.shape[0])
    total_prods = int(df_enr["produto"].nunique())
    total_vol   = float(df_id["total"].sum())
    total_litros_geral = float(df_id["total_litros"].sum(skipna=True))
    total_kg_geral = float(df_id["total_kg"].sum(skipna=True))

    maior_vol_row  = df_id.sort_values(["total_litros", "total_kg", "total"], ascending=[False, False, False], na_position="last").head(1)
    mais_marcas_row = df_id.sort_values("n_produtos", ascending=False).head(1)
    maior_vol_txt = (
        _fmt_volume(
            maior_vol_row["total_litros"].iloc[0],
            maior_vol_row["total_kg"].iloc[0],
            maior_vol_row["total"].iloc[0],
        ) if not maior_vol_row.empty else "—"
    )
    maior_vol_pa   = maior_vol_row["principio_ativo"].iloc[0]      if not maior_vol_row.empty  else "—"
    mais_marcas_txt = f"{int(mais_marcas_row['n_produtos'].iloc[0])} prod." if not mais_marcas_row.empty else "—"
    mais_marcas_pa  = mais_marcas_row["principio_ativo"].iloc[0]   if not mais_marcas_row.empty else "—"

    # ── 4. Header ────────────────────────────────────────────────────────────
    st.markdown(f"""
    <div style="display:flex;align-items:center;gap:16px;margin-bottom:20px">
      <div style="width:6px;height:36px;border-radius:3px;
                  background:linear-gradient(180deg,var(--c-ok),var(--c-info));flex-shrink:0"></div>
      <div>
        <div style="font-size:20px;font-weight:800;letter-spacing:-0.5px;color:var(--c-text)">
          Princípios Ativos em Estoque
        </div>
        <div style="font-size:12px;color:var(--c-muted);margin-top:2px">
          {total_pa} princípios · {total_prods} produtos comerciais · {_fmt_volume(total_litros_geral if total_litros_geral > 0 else None, total_kg_geral if total_kg_geral > 0 else None, total_vol)} total
        </div>
      </div>
    </div>
    """, unsafe_allow_html=True)

    # ── 5. KPI cards ─────────────────────────────────────────────────────────
    st.markdown(f"""
    <div style="display:grid;grid-template-columns:repeat(4,1fr);gap:12px;margin-bottom:20px">
      <div style="background:var(--c-surface-2);border:none;border-radius:12px;padding:14px 18px">
        <div style="font-size:11px;color:var(--c-muted);margin-bottom:6px">Princípios Ativos</div>
        <div style="font-size:22px;font-weight:800;color:var(--c-ok)">{total_pa}</div>
      </div>
      <div style="background:var(--c-surface-2);border:none;border-radius:12px;padding:14px 18px">
        <div style="font-size:11px;color:var(--c-muted);margin-bottom:6px">Produtos Comerciais</div>
        <div style="font-size:22px;font-weight:800;color:var(--c-info)">{total_prods}</div>
      </div>
      <div style="background:var(--c-surface-2);border:none;border-radius:12px;padding:14px 18px">
        <div style="font-size:11px;color:var(--c-muted);margin-bottom:6px">Maior Volume</div>
        <div style="font-size:18px;font-weight:800;color:var(--c-warn-ink)">{maior_vol_txt}</div>
        <div style="font-size:10px;color:var(--c-muted);margin-top:2px;overflow:hidden;
                    text-overflow:ellipsis;white-space:nowrap" title="{maior_vol_pa}">{maior_vol_pa}</div>
      </div>
      <div style="background:var(--c-surface-2);border:none;border-radius:12px;padding:14px 18px">
        <div style="font-size:11px;color:var(--c-muted);margin-bottom:6px">Mais Marcas</div>
        <div style="font-size:18px;font-weight:800;color:var(--c-purple)">{mais_marcas_txt}</div>
        <div style="font-size:10px;color:var(--c-muted);margin-top:2px;overflow:hidden;
                    text-overflow:ellipsis;white-space:nowrap" title="{mais_marcas_pa}">{mais_marcas_pa}</div>
      </div>
    </div>
    """, unsafe_allow_html=True)

    # ── 6. Controles ─────────────────────────────────────────────────────────
    col_type, _ = st.columns([2, 4])
    with col_type:
        chart_type = st.radio(
            "Tipo", ["⬛ Barras", "🔵 Pizza"],
            key="pa_chart_type", horizontal=True, label_visibility="collapsed",
        )
    top_n = 20

    # ── 7. Preparar dados do gráfico ─────────────────────────────────────────
    df_plot = df_id.head(top_n).copy()

    if df_plot.empty:
        st.warning(
            f"Nenhum produto do estoque foi reconhecido no catálogo de P.A. "
            f"({n_nao_id} produto(s) sem correspondência)."
        )
        with st.expander("🔍 Diagnóstico — produtos do estoque sem P.A. mapeado", expanded=True):
            df_nao_id_diag = (
                df_enr[df_enr["principio_ativo"] == "Não identificado"]
                [["produto", "categoria", "quantidade"]]
                .sort_values("produto")
            )
            st.caption(
                f"Mapa carregado: **{len(mapa_combinado)} produto(s)** do catálogo. "
                "Verifique se os nomes abaixo coincidem com os da planilha **produtos_CAMDA.xlsx**."
            )
            st.dataframe(
                df_nao_id_diag.rename(columns={
                    "produto": "Produto no Estoque", "categoria": "Categoria", "quantidade": "Qtd"
                }),
                hide_index=True, use_container_width=True,
            )
            if mapa_combinado:
                st.caption(f"Exemplos no catálogo: `{'` · `'.join(sorted(mapa_combinado.keys())[:10])}`")
                nomes_est = sorted(df_enr["produto"].str.upper().unique())[:10]
                st.caption(f"Exemplos no estoque:  `{'` · `'.join(nomes_est)}`")
        return

    # ── 8. Estado de seleção ──────────────────────────────────────────────────
    if "pa_selected" not in st.session_state:
        st.session_state["pa_selected"] = None
    # pa_chart_ver: muda a key do widget para forçar reset da seleção interna
    if "pa_chart_ver" not in st.session_state:
        st.session_state["pa_chart_ver"] = 0
    pa_sel = st.session_state["pa_selected"]
    # Reset apenas se o PA não existe mais nos dados — não pelo limite top_n
    if pa_sel and pa_sel not in df_id["principio_ativo"].values:
        st.session_state["pa_selected"] = None
        pa_sel = None

    # ── 9. Montar gráfico Plotly ──────────────────────────────────────────────
    cores = [_PA_PALETTE[i % len(_PA_PALETTE)] for i in range(len(df_plot))]
    pa_list = df_plot["principio_ativo"].tolist()

    def _rgba(hex_color: str, alpha: float) -> str:
        r, g, b = int(hex_color[1:3], 16), int(hex_color[3:5], 16), int(hex_color[5:7], 16)
        return f"rgba({r},{g},{b},{alpha})"

    if "Barras" in chart_type:
        bar_colors = [
            "#FFB020" if pa == pa_sel else (c if pa_sel is None else _rgba(c, 0.35))
            for pa, c in zip(pa_list, cores)
        ]
        _y_vals = [
            ((v if pd.notna(v) and v > 0 else 0) + (k if pd.notna(k) and k > 0 else 0)) or u
            for v, k, u in zip(df_plot["total_litros"], df_plot["total_kg"], df_plot["total"])
        ]
        _text_vals = [
            _fmt_volume(v, k, u)
            for v, k, u in zip(df_plot["total_litros"], df_plot["total_kg"], df_plot["total"])
        ]
        _hover_custom = list(zip(
            df_plot["n_produtos"].tolist(),
            _text_vals,
        ))
        fig = go.Figure(go.Bar(
            x=pa_list,
            y=_y_vals,
            marker_color=bar_colors,
            marker_line_width=0,
            text=_text_vals,
            textposition="outside",
            textfont=dict(size=10, color="#F2F2F2"),
            hovertemplate="<b>%{x}</b><br>Volume: %{customdata[1]}<br>Produtos: %{customdata[0]}<extra></extra>",
            customdata=_hover_custom,
        ))
        fig.update_layout(
            paper_bgcolor="#1C1D21",
            plot_bgcolor="#1C1D21",
            font=dict(color="#F2F2F2", size=11),
            height=380,
            margin=dict(l=10, r=20, t=30, b=100),
            xaxis=dict(
                gridcolor="#2E3036", showgrid=False, showline=False,
                tickangle=-35, tickfont=dict(size=10, color="#A3A5AB"),
            ),
            yaxis=dict(
                gridcolor="#2E3036", showgrid=True, gridwidth=1,
                tickfont=dict(size=11, color="#A3A5AB"),
                title=dict(text="Volume (L / kg)", font=dict(size=11, color="#A3A5AB")),
            ),
            showlegend=False,
            bargap=0.3,
            clickmode="event+select",
            dragmode=False,
        )
    else:  # Pizza / donut
        pie_line_colors = ["#FFB020" if pa == pa_sel else "rgba(0,0,0,0)" for pa in pa_list]
        pie_line_widths = [3 if pa == pa_sel else 0 for pa in pa_list]
        pie_opacities   = [1.0 if pa_sel is None or pa == pa_sel else 0.3 for pa in pa_list]
        _pie_vals = [
            ((v if pd.notna(v) and v > 0 else 0) + (k if pd.notna(k) and k > 0 else 0)) or u
            for v, k, u in zip(df_plot["total_litros"], df_plot["total_kg"], df_plot["total"])
        ]
        _pie_hover = [
            _fmt_volume(v, k, u)
            for v, k, u in zip(df_plot["total_litros"], df_plot["total_kg"], df_plot["total"])
        ]
        fig = go.Figure(go.Pie(
            labels=pa_list,
            values=_pie_vals,
            marker=dict(
                colors=[_rgba(c, o) for c, o in zip(cores, pie_opacities)],
                line=dict(color=pie_line_colors, width=pie_line_widths),
            ),
            textinfo="label+percent",
            textfont=dict(size=10),
            hovertemplate="<b>%{label}</b><br>%{customdata} (%{percent})<extra></extra>",
            customdata=_pie_hover,
            hole=0.35,
            sort=False,
        ))
        fig.update_layout(
            paper_bgcolor="#1C1D21",
            font=dict(color="#F2F2F2", size=11),
            height=420,
            margin=dict(l=10, r=10, t=30, b=30),
            legend=dict(bgcolor="#1C1D21", bordercolor="#2E3036", font=dict(size=10, color="#A3A5AB")),
            clickmode="event+select",
            dragmode=False,
        )

    # ── 10. Renderizar gráfico (com suporte a click via on_select) ────────────
    st.caption("Clique em uma barra para ver os detalhes por produto comercial")
    _chart_key = f"pa_main_chart_v{st.session_state['pa_chart_ver']}"
    try:
        event = st.plotly_chart(
            fig, use_container_width=True,
            config={"displayModeBar": False, "scrollZoom": False},
            on_select="rerun",
            key=_chart_key,
        )
        if event and event.selection and event.selection.points:
            pt = event.selection.points[0]
            clicked_pa = pt.get("x") or pt.get("label")
            if clicked_pa:
                novo = None if clicked_pa == st.session_state["pa_selected"] else clicked_pa
                st.session_state["pa_selected"] = novo
                # Incrementa versão → nova key no próximo rerun → reset da seleção
                # do widget, evitando que o "ghost click" dispare o toggle infinito
                st.session_state["pa_chart_ver"] += 1
                st.rerun()
    except TypeError:
        # Streamlit < 1.35 — sem on_select
        st.plotly_chart(fig, use_container_width=True, config={"displayModeBar": False, "editable": False, "scrollZoom": False})

    _n_fallback = int(df_plot["n_sem_vol"].sum())
    if _n_fallback > 0:
        st.caption(
            f"\\* {_n_fallback} produto(s) sem volume identificável no nome — "
            "exibido em unidades. Inclua o tamanho da embalagem no nome (ex: 5L, 20L, 500ML, 5KG)."
        )

    # ── 11. Selectbox de drill-down (complementar ao click) ───────────────────
    # Usa key dinâmica (pa_chart_ver) para que o widget redefina seu valor
    # sempre que o gráfico muda pa_sel via click — evita dessincronia.
    opcoes_pa = ["— selecione —"] + sorted(df_id["principio_ativo"].tolist())
    idx_atual = opcoes_pa.index(pa_sel) if pa_sel in opcoes_pa else 0
    pa_sel_box = st.selectbox(
        "Ou selecione um princípio ativo:",
        opcoes_pa,
        index=idx_atual,
        key=f"pa_drilldown_sel_{st.session_state['pa_chart_ver']}",
    )
    if pa_sel_box != "— selecione —" and pa_sel_box != pa_sel:
        st.session_state["pa_selected"] = pa_sel_box
        st.session_state["pa_chart_ver"] += 1  # reset chart para limpar seleção visual
        st.rerun()
    elif pa_sel_box == "— selecione —" and pa_sel is not None:
        st.session_state["pa_selected"] = None
        st.session_state["pa_chart_ver"] += 1
        st.rerun()

    pa_sel = st.session_state["pa_selected"]

    # ── 12. Painel de detalhe com mini-barras ─────────────────────────────────
    if pa_sel:
        df_drill = df_enr[df_enr["principio_ativo"] == pa_sel].sort_values("quantidade", ascending=False)
        if not df_drill.empty:
            total_drill = float(df_drill["quantidade"].sum())
            total_drill_litros = float(df_drill["volume_litros"].sum(skipna=True))
            total_drill_kg = float(df_drill["volume_kg"].sum(skipna=True))
            mini_bars = ""
            for i, (_, r) in enumerate(df_drill.iterrows()):
                pct = (r["quantidade"] / total_drill * 100) if total_drill > 0 else 0
                cor = _PA_PALETTE[i % len(_PA_PALETTE)]
                _lit_emb = r.get("litros_emb")
                _vol_l = r.get("volume_litros")
                _kg_emb = r.get("kg_emb")
                _vol_k = r.get("volume_kg")
                if pd.notna(_vol_l) and _vol_l is not None:
                    _lit_fmt = str(int(_lit_emb)) if _lit_emb == int(_lit_emb) else f"{_lit_emb:.3f}".rstrip("0")
                    _vol_fmt = f"{int(_vol_l):,}".replace(",", ".")
                    _vol_str = f"{int(r['quantidade'])} un × {_lit_fmt}L = {_vol_fmt}L"
                elif pd.notna(_vol_k) and _vol_k is not None:
                    _kg_fmt = str(int(_kg_emb)) if _kg_emb == int(_kg_emb) else f"{_kg_emb:.3f}".rstrip("0")
                    _vk_fmt = f"{int(_vol_k):,}".replace(",", ".") if _vol_k >= 1 else f"{_vol_k:.1f}"
                    _vol_str = f"{int(r['quantidade'])} un × {_kg_fmt}kg = {_vk_fmt}kg"
                else:
                    _vol_str = f"{int(r['quantidade'])} un.*"
                # Sem indentação: Markdown trata 4+ espaços como bloco de código
                _cod = str(r.get("codigo", ""))
                _cod_html = (
                    f'<span style="color:var(--c-muted);font-size:10px;margin-left:6px">'
                    f'[{_cod}]</span>'
                ) if _cod and not _cod.startswith("AUTO_") else ""
                mini_bars += (
                    f'<div style="margin-bottom:10px">'
                    f'<div style="display:flex;justify-content:space-between;font-size:12px;margin-bottom:4px">'
                    f'<span style="color:var(--c-text)">{r["produto"]}{_cod_html}</span>'
                    f'<span style="color:{cor};font-weight:700">{_vol_str}</span>'
                    f'</div>'
                    f'<div style="background:var(--c-surface-2);border-radius:4px;height:8px;overflow:hidden">'
                    f'<div style="width:{pct:.1f}%;height:100%;background:{cor};'
                    f'border-radius:4px;transition:width 0.5s ease"></div>'
                    f'</div>'
                    f'</div>'
                )

            n_d = len(df_drill)
            plural = "s" if n_d != 1 else ""
            _total_txt = _fmt_volume(
                total_drill_litros if total_drill_litros > 0 else None,
                total_drill_kg if total_drill_kg > 0 else None,
                total_drill,
            )
            html_painel = (
                '<div style="background:var(--c-surface-2);border:1px solid var(--c-ok);border-radius:16px;'
                'padding:20px;margin-top:8px;animation:_paFadeIn 0.25s ease">'
                '<div style="display:flex;align-items:flex-start;'
                'justify-content:space-between;margin-bottom:16px">'
                '<div>'
                f'<div style="font-size:15px;font-weight:700;color:var(--c-ok)">🧬 {pa_sel}</div>'
                f'<div style="font-size:12px;color:var(--c-muted);margin-top:2px">'
                f'{n_d} produto{plural} comerci{"ais" if n_d != 1 else "al"}'
                '</div>'
                '</div>'
                '</div>'
                + mini_bars +
                '<div style="display:flex;justify-content:flex-end;padding-top:12px;'
                'border-top:1px solid var(--c-surface-2);font-size:14px;font-weight:700">'
                '<span style="color:var(--c-muted);margin-right:8px">Total:</span>'
                f'<span style="color:var(--c-warn-ink)">{_total_txt}</span>'
                '</div>'
                '</div>'
                '<style>'
                '@keyframes _paFadeIn{'
                'from{opacity:0;transform:translateY(8px)}'
                'to{opacity:1;transform:translateY(0)}'
                '}'
                '</style>'
            )
            st.markdown(html_painel, unsafe_allow_html=True)

            if st.button("✕ Fechar detalhe", key="pa_close_btn"):
                st.session_state["pa_selected"] = None
                st.session_state["pa_chart_ver"] += 1
                st.rerun()

    # ── 13. Produtos sem P.A. mapeado ─────────────────────────────────────────
    if n_nao_id > 0:
        st.caption(
            f"ℹ️ {n_nao_id} produto(s) sem mapeamento de P.A. "
            "Use **🔍 Mapear / corrigir P.A.** no topo desta aba para mapear."
        )



def _render_resumo_classes_vet(df_vet: pd.DataFrame):
    """Resumo por classe veterinária — piores primeiro (mais itens em RUPTURA/ATENÇÃO)."""
    if df_vet.empty:
        return

    linhas_resumo = []
    for classe, g in df_vet.groupby("classe", sort=False):
        n_crit = int((g["faixa"] == _FAIXA_CRITICA).sum())
        n_baixo = int((g["faixa"] == _FAIXA_BAIXA).sum())
        # dropna antes da mediana: classe só com MORTO (cobertura NaN) senão
        # dispara RuntimeWarning "Mean of empty slice" do numpy
        _cob_validas = g["cobertura_meses"].dropna()
        mediana = _cob_validas.median() if not _cob_validas.empty else float("nan")
        linhas_resumo.append({
            "classe": classe, "itens": len(g), "crit": n_crit, "baixo": n_baixo,
            "problemas": n_crit + n_baixo, "mediana": mediana,
        })
    # Piores primeiro: mais itens problemáticos, depois menor cobertura mediana
    linhas_resumo.sort(
        key=lambda x: (-x["problemas"], x["mediana"] if pd.notna(x["mediana"]) else 1e9, -x["itens"])
    )

    corpo = ""
    for x in linhas_resumo:
        med = "—" if pd.isna(x["mediana"]) else f'{x["mediana"]:.1f}'.rstrip("0").rstrip(".")
        cor_classe = "#A3A5AB" if x["classe"] == _CLASSE_VET_SEM else "#F2F2F2"
        crit_html = (f'<span style="color:{_FAIXAS_COBERTURA[_FAIXA_CRITICA]["cor"]};font-weight:700">'
                     f'{x["crit"]}</span>') if x["crit"] else '<span style="color:var(--c-label)">0</span>'
        baixo_html = (f'<span style="color:{_FAIXAS_COBERTURA[_FAIXA_BAIXA]["cor"]};font-weight:700">'
                      f'{x["baixo"]}</span>') if x["baixo"] else '<span style="color:var(--c-label)">0</span>'
        corpo += (
            f'<tr>'
            f'<td style="padding:6px 8px;border-bottom:1px solid var(--c-surface-2);color:{cor_classe};font-size:12px">'
            f'{x["classe"]}</td>'
            f'<td style="padding:6px 8px;border-bottom:1px solid var(--c-surface-2);text-align:right;'
            f'color:var(--c-text-2);font-family:\'IBM Plex Mono\',monospace;font-size:12px">{x["itens"]}</td>'
            f'<td style="padding:6px 8px;border-bottom:1px solid var(--c-surface-2);text-align:right;'
            f'font-family:\'IBM Plex Mono\',monospace;font-size:12px">{crit_html}</td>'
            f'<td style="padding:6px 8px;border-bottom:1px solid var(--c-surface-2);text-align:right;'
            f'font-family:\'IBM Plex Mono\',monospace;font-size:12px">{baixo_html}</td>'
            f'<td style="padding:6px 8px;border-bottom:1px solid var(--c-surface-2);text-align:right;'
            f'color:var(--c-text-2);font-family:\'IBM Plex Mono\',monospace;font-size:12px">{med}</td>'
            f'</tr>'
        )

    cab = ''.join(
        f'<th style="padding:6px 8px;text-align:{al};font-size:10px;color:var(--c-muted);'
        f'text-transform:uppercase;letter-spacing:1px;font-weight:700;'
        f'border-bottom:1px solid var(--c-surface-2)">{t}</th>'
        for t, al in [("Classe", "left"), ("Itens", "right"),
                      (f'{_FAIXAS_COBERTURA[_FAIXA_CRITICA]["icone"]} Crítico', "right"),
                      (f'{_FAIXAS_COBERTURA[_FAIXA_BAIXA]["icone"]} Baixo', "right"),
                      ("Cob. mediana", "right")]
    )
    st.markdown(
        f'<div style="background:var(--c-surface-2);border:none;border-radius:16px;'
        f'padding:16px 18px;margin-top:8px">'
        f'<div style="font-size:14px;font-weight:700;color:var(--c-text);margin-bottom:10px">'
        f'🐄 Resumo por classe veterinária '
        f'<span style="font-size:11px;color:var(--c-muted);font-weight:400">'
        f'· {len(linhas_resumo)} classe(s) · piores primeiro</span></div>'
        f'<table style="width:100%;border-collapse:collapse"><thead><tr>{cab}</tr></thead>'
        f'<tbody>{corpo}</tbody></table></div>',
        unsafe_allow_html=True,
    )


def _render_classificar_vet_expander(df_cob: pd.DataFrame):
    """Expander de manutenção: classifica os medicamentos ainda sem classe."""
    df_vet = df_cob[df_cob["categoria"].isin(_CATEGORIAS_VET_COBERTURA)]
    if df_vet.empty:
        return
    df_sem = df_vet[df_vet["classe"] == _CLASSE_VET_SEM].sort_values(
        ["vendas_90d", "qtd_disponivel"], ascending=[False, False]
    )

    st.markdown("---")
    titulo = (f"🐄 Classificar veterinária — {len(df_sem)} item(ns) sem classe"
              if len(df_sem) else "🐄 Classificar veterinária — tudo classificado ✅")
    with st.expander(titulo, expanded=False):
        if df_sem.empty:
            st.caption("Todos os medicamentos com giro já têm classe definida.")
            return

        senha = st.text_input("🔑 Senha para edição", type="password",
                              key="cob_vet_senha", placeholder="Digite a senha…")
        if senha and not _senha_confere(senha, EDIT_PASSWORD):
            st.error("Senha incorreta.")
            return
        if not _senha_confere(senha, EDIT_PASSWORD):
            if not EDIT_PASSWORD:
                st.error("⚠️ Senha de edição não configurada. Defina **CAMDA_EDIT_PASSWORD** nos Secrets do app.")
            else:
                st.caption("Informe a senha de edição para classificar os itens.")
            return

        st.caption(
            "Selecione um ou mais produtos e grave a mesma classe/espécie/segmento "
            "para todos. Itens sem venda nos últimos 90 dias aparecem no fim da lista."
        )
        _rot = {f'{r["codigo"]} — {r["produto"]}': str(r["codigo"])
                for _, r in df_sem.iterrows()}
        escolhidos = st.multiselect("Produtos", list(_rot), key="cob_vet_itens",
                                    max_selections=50)

        _classes_existentes = sorted(
            c for c in df_vet["classe"].unique() if c != _CLASSE_VET_SEM
        )
        _opts_classe = list(dict.fromkeys(_classes_existentes + _CLASSES_VET_SUGERIDAS))
        _OUTRA = "➕ Outra (digitar)"
        c1, c2, c3 = st.columns(3)
        with c1:
            classe_pick = st.selectbox("Classe", _opts_classe + [_OUTRA], key="cob_vet_classe_in")
        with c2:
            especie = st.selectbox("Espécie", [""] + _ESPECIES_VET, key="cob_vet_especie_in")
        with c3:
            segmento = st.selectbox("Segmento", [""] + _SEGMENTOS_VET, key="cob_vet_segmento_in")

        classe = classe_pick
        if classe_pick == _OUTRA:
            classe = st.text_input("Nova classe", key="cob_vet_classe_nova",
                                   placeholder="Ex.: Antisséptico")
        obs = st.text_input("Observação (opcional)", key="cob_vet_obs")

        if st.button("💾 Gravar classificação", key="cob_vet_salvar", type="primary"):
            codigos = [_rot[e] for e in escolhidos]
            ok, msg = salvar_classificacao_vet(codigos, classe, especie, segmento, obs)
            if ok:
                get_cobertura_estoque.clear()
                st.success(msg)
                st.rerun()
            else:
                st.error(msg)


def build_cobertura_tab(df_cob: pd.DataFrame):
    """Aba 📉 Cobertura — análise dinâmica de cobertura de estoque por velocidade de venda."""
    if df_cob.empty:
        st.info("Sem dados suficientes — carregue o estoque mestre e o histórico de vendas do BI.")
        return

    contagens = {f: int((df_cob["faixa"] == f).sum()) for f in _FAIXAS_COBERTURA}

    # ── Header (padrão da aba Princípios Ativos) ─────────────────────────────
    n_analisados = len(df_cob)
    st.markdown(f"""
    <div style="display:flex;align-items:center;gap:16px;margin-bottom:20px">
      <div style="width:6px;height:36px;border-radius:3px;
                  background:linear-gradient(180deg,var(--c-crit),var(--c-info));flex-shrink:0"></div>
      <div>
        <div style="font-size:20px;font-weight:800;letter-spacing:-0.5px;color:var(--c-text)">
          Cobertura de Estoque
        </div>
        <div style="font-size:12px;color:var(--c-muted);margin-top:2px">
          {n_analisados} produtos analisados · velocidade = vendas dos últimos 90 dias ÷ 3 · estoque físico disponível
        </div>
      </div>
    </div>
    """, unsafe_allow_html=True)

    # ── 🔥 Escoar com urgência: MORTO/EXCESSO com lote vencendo ≤ 180 dias ───
    hoje = datetime.now(tz=_BRT).date()
    df_val = get_validade_lotes()
    urgentes = []
    if not df_val.empty and "VENCIMENTO" in df_val.columns:
        risco = df_cob[df_cob["faixa"].isin(["MORTO", "EXCESSO"])]
        idx_risco = {_pnorm(str(p)): i for i, p in zip(risco.index, risco["produto"])}
        # Fallback sem sufixo de tamanho/formulação (mesma cascata dos P. Ativos)
        idx_risco_s = {_pstrip(k): i for k, i in idx_risco.items()}
        lim = hoje + timedelta(days=180)
        lotes = df_val[df_val["VENCIMENTO"].notna() & (df_val["VENCIMENTO"].dt.date <= lim)]
        for _, lt in lotes.iterrows():
            chave = _nome_validade_key(lt["PRODUTO"])
            i = idx_risco.get(chave)
            if i is None:
                i = idx_risco_s.get(_pstrip(chave))
            if i is None:
                continue
            r = risco.loc[i]
            urgentes.append({
                "produto": r["produto"], "codigo": r["codigo"], "faixa": r["faixa"],
                "lote": lt["LOTE"], "venc": lt["VENCIMENTO"].date(),
                "dias": (lt["VENCIMENTO"].date() - hoje).days,
                "qtd_lote": int(lt["QUANTIDADE"]), "qtd_disp": int(r["qtd_disponivel"]),
            })
        urgentes.sort(key=lambda u: u["dias"])

    if urgentes:
        linhas_urg = ""
        for u in urgentes[:30]:
            if u["dias"] < 0:
                prazo = f'<span style="color:var(--c-crit);font-weight:700">VENCIDO há {-u["dias"]}d</span>'
            else:
                cor_d = "#FF5A5A" if u["dias"] <= 60 else "#FFB020"
                prazo = f'<span style="color:{cor_d};font-weight:700">vence em {u["dias"]}d</span>'
            fx = _FAIXAS_COBERTURA[u["faixa"]]
            linhas_urg += (
                f'<div style="display:flex;justify-content:space-between;align-items:center;gap:10px;'
                f'padding:6px 0;border-bottom:1px solid var(--c-surface-2);font-size:12px">'
                f'<span style="color:var(--c-text);min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">'
                f'{u["produto"]} <span style="color:var(--c-muted);font-size:10px">[{u["codigo"]}]</span>'
                f'<span style="color:{fx["cor"]};font-size:10px;margin-left:6px">{fx["icone"]} {u["faixa"]}</span></span>'
                f'<span style="white-space:nowrap;font-family:\'IBM Plex Mono\',monospace;font-size:11px">'
                f'<span style="color:var(--c-text-2)">lote {u["lote"]} · {u["qtd_lote"]} un · {u["venc"].strftime("%d/%m/%Y")} · </span>{prazo}</span>'
                f'</div>'
            )
        extra_urg = f'<div style="font-size:11px;color:var(--c-muted);margin-top:6px">+ {len(urgentes)-30} lote(s) — ver aba 📅 Validade</div>' if len(urgentes) > 30 else ""
        st.markdown(
            f'<div style="background:var(--c-surface-2);border:1px solid var(--c-crit);border-radius:12px;'
            f'padding:14px 18px;margin-bottom:20px">'
            f'<div style="font-size:14px;font-weight:800;color:var(--c-crit);margin-bottom:8px">'
            f'🔥 Escoar com urgência — {len(urgentes)} lote(s) de itens MORTO/EXCESSO vencendo em ≤ 180 dias</div>'
            f'{linhas_urg}{extra_urg}</div>',
            unsafe_allow_html=True,
        )

    # ── Cards KPI (um por faixa) ─────────────────────────────────────────────
    cards = ""
    for f, meta in _FAIXAS_COBERTURA.items():
        cards += (
            f'<div style="background:var(--c-surface-2);border:none;border-radius:12px;padding:12px 14px">'
            f'<div style="font-size:10px;color:var(--c-muted);margin-bottom:4px;text-transform:uppercase;'
            f'letter-spacing:1px">{meta["icone"]} {f}</div>'
            f'<div style="font-size:22px;font-weight:700;color:{meta["cor"]};'
            f'font-family:\'IBM Plex Mono\',monospace">{contagens[f]}</div>'
            f'<div style="font-size:10px;color:var(--c-muted);margin-top:2px">{meta["desc"]}</div>'
            f'</div>'
        )
    st.markdown(
        f'<div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(110px,1fr));'
        f'gap:10px;margin-bottom:14px">{cards}</div>',
        unsafe_allow_html=True,
    )

    # ── Seleção de faixa + filtros ───────────────────────────────────────────
    opcoes_faixa = ["Todas"] + [f'{m["icone"]} {f}' for f, m in _FAIXAS_COBERTURA.items()]
    sel = st.radio("Faixa", opcoes_faixa, key="cob_faixa_sel", horizontal=True,
                   label_visibility="collapsed")
    faixa_sel = sel.split(" ", 1)[1] if sel != "Todas" else None

    col_cat, col_busca = st.columns([2, 3])
    with col_cat:
        cats = ["Todas as categorias"] + sort_categorias(sorted(df_cob["categoria"].dropna().unique()))
        cat_sel = st.selectbox("Categoria", cats, key="cob_cat_sel", label_visibility="collapsed")
    with col_busca:
        busca = st.text_input("Buscar produto", key="cob_busca",
                              placeholder="🔎 Buscar por nome ou código…",
                              label_visibility="collapsed")

    # ── Dimensão veterinária: só quando a categoria escolhida é de medicamentos ──
    is_vet = cat_sel in _CATEGORIAS_VET_COBERTURA
    classe_sel = segmento_sel = None
    if is_vet:
        _base_vet = df_cob[df_cob["categoria"] == cat_sel]
        _classes = sorted(c for c in _base_vet["classe"].unique() if c != _CLASSE_VET_SEM)
        if (_base_vet["classe"] == _CLASSE_VET_SEM).any():
            _classes.append(_CLASSE_VET_SEM)  # sempre por último
        _segmentos = sorted(s for s in _base_vet["segmento"].unique() if s)
        col_cls, col_seg = st.columns(2)
        with col_cls:
            classe_sel = st.selectbox("Classe veterinária", ["Todas as classes"] + _classes,
                                      key="cob_vet_classe", label_visibility="collapsed")
        with col_seg:
            segmento_sel = st.selectbox("Segmento", ["Todos os segmentos"] + _segmentos,
                                        key="cob_vet_segmento", label_visibility="collapsed")

    df_view = df_cob
    if cat_sel != "Todas as categorias":
        df_view = df_view[df_view["categoria"] == cat_sel]
    if busca.strip():
        df_view = df_view[
            df_view["produto"].str.contains(busca.strip(), case=False, na=False, regex=False)
            | df_view["codigo"].astype(str).str.contains(busca.strip(), case=False, na=False, regex=False)
        ]
    if is_vet and segmento_sel != "Todos os segmentos":
        df_view = df_view[df_view["segmento"] == segmento_sel]

    # Resumo por classe: antes dos filtros de classe/faixa, senão a contagem de
    # CRÍTICO/BAIXO viraria só o espelho do filtro escolhido.
    if is_vet:
        _render_resumo_classes_vet(df_view)

    if is_vet and classe_sel != "Todas as classes":
        df_view = df_view[df_view["classe"] == classe_sel]
    if faixa_sel:
        df_view = df_view[df_view["faixa"] == faixa_sel]

    if df_view.empty:
        st.caption("Nenhum produto nesta combinação de filtros.")
        _render_classificar_vet_expander(df_cob)
        return

    # ── Ordenação por faixa: RUPTURA = mais urgente primeiro (cobertura asc);
    #    MORTO = maior quantidade parada primeiro ────────────────────────────
    _ORD_FAIXA = {f: i for i, f in enumerate(_FAIXAS_COBERTURA)}
    df_view = df_view.assign(_ord=df_view["faixa"].map(_ORD_FAIXA)).sort_values(
        ["_ord", "cobertura_meses", "qtd_disponivel"],
        ascending=[True, True, False],
        na_position="last",
    )
    morto_mask = df_view["faixa"] == "MORTO"
    if morto_mask.any():
        df_view = pd.concat([
            df_view[~morto_mask],
            df_view[morto_mask].sort_values("qtd_disponivel", ascending=False),
        ])

    LIMITE = 80
    max_qtd_morto = int(df_view.loc[morto_mask, "qtd_disponivel"].max()) if morto_mask.any() else 1
    linhas = ""
    for _, r in df_view.head(LIMITE).iterrows():
        meta = _FAIXAS_COBERTURA[r["faixa"]]
        cor = meta["cor"]
        disp = int(r["qtd_disponivel"])
        vel = r["velocidade_mensal"]
        cob = r["cobertura_meses"]
        if r["faixa"] == "MORTO":
            # Sem velocidade: barra proporcional à quantidade parada
            pct = (disp / max_qtd_morto * 100) if max_qtd_morto > 0 else 0
            badge = (' <span style="background:rgba(255,176,32,0.15);color:var(--c-warn-ink);font-size:9px;'
                     'padding:1px 6px;border-radius:8px;font-weight:700">esfriando</span>'
                     ) if r["esfriando"] else ""
            janela = "90" if r["esfriando"] else "180"
            detalhe = f"{disp} un · sem vendas há {janela}d+"
        else:
            pct = min(cob / 6.0, 1.0) * 100 if pd.notna(cob) else 0
            badge = ""
            vel_txt = f"{vel:.1f}".rstrip("0").rstrip(".")
            cob_txt = f"{cob:.1f}".rstrip("0").rstrip(".")
            detalhe = f"{disp} un · vende {vel_txt}/mês · {cob_txt} meses de cobertura"
        _cod = str(r["codigo"])
        _cod_html = (
            f'<span style="color:var(--c-muted);font-size:10px;margin-left:6px">[{_cod}]</span>'
        ) if _cod and not _cod.startswith("AUTO_") else ""
        if is_vet:
            _cor_cls = "#A3A5AB" if r["classe"] == _CLASSE_VET_SEM else "#B69CFF"
            _cod_html += (f'<span style="color:{_cor_cls};font-size:10px;margin-left:6px">'
                          f'· {r["classe"]}</span>')
        # Sem indentação: Markdown trata 4+ espaços como bloco de código
        linhas += (
            f'<div style="margin-bottom:10px">'
            f'<div style="display:flex;justify-content:space-between;gap:10px;font-size:12px;margin-bottom:4px">'
            f'<span style="color:var(--c-text);min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">'
            f'{meta["icone"]} {r["produto"]}{_cod_html}{badge}</span>'
            f'<span style="color:{cor};font-weight:700;white-space:nowrap">{detalhe}</span>'
            f'</div>'
            f'<div style="background:var(--c-surface-2);border-radius:4px;height:8px;overflow:hidden">'
            f'<div style="width:{pct:.1f}%;height:100%;background:{cor};'
            f'border-radius:4px;transition:width 0.5s ease"></div>'
            f'</div>'
            f'</div>'
        )

    titulo_lista = f'{_FAIXAS_COBERTURA[faixa_sel]["icone"]} {faixa_sel}' if faixa_sel else "Todas as faixas"
    st.markdown(
        f'<div style="background:var(--c-surface-2);border:none;border-radius:16px;'
        f'padding:20px;margin-top:8px">'
        f'<div style="display:flex;justify-content:space-between;margin-bottom:14px">'
        f'<span style="font-size:14px;font-weight:700;color:var(--c-text)">{titulo_lista}</span>'
        f'<span style="font-size:12px;color:var(--c-muted)">{len(df_view)} produto(s)</span>'
        f'</div>{linhas}</div>',
        unsafe_allow_html=True,
    )
    if len(df_view) > LIMITE:
        st.caption(f"Mostrando os {LIMITE} primeiros de {len(df_view)} — refine com os filtros acima.")

    _render_classificar_vet_expander(df_cob)


def reset_db():
    try:
        conn = get_db()
        conn.execute("DELETE FROM estoque_mestre")
        conn.execute("DELETE FROM historico_uploads")
        conn.execute("DELETE FROM reposicao_loja")
        conn.commit()
        sync_db()
    except Exception as e:
        st.error(f"❌ Erro ao limpar banco: {_msg_erro_banco(e)}")


def marcar_reposto(item_id: int):
    try:
        conn = get_db()
        conn.execute(
            "UPDATE reposicao_loja SET reposto = 1, reposto_em = ? WHERE id = ?",
            [datetime.now(tz=_BRT).strftime("%Y-%m-%d %H:%M:%S"), item_id]
        )
        conn.commit()
        sync_db()
    except Exception as e:
        st.error(f"❌ Erro ao marcar reposto: {_msg_erro_banco(e)}")


def registrar_divergencia_manual(codigo: str, delta: int, cooperado: str = "") -> tuple:
    """Registra divergência (sobra/falta) na tabela dedicada, permitindo múltiplos registros por produto.
    delta > 0 = sobrando, delta < 0 = faltando.
    """
    try:
        conn = get_db()
        row = conn.execute(
            "SELECT produto, categoria FROM estoque_mestre WHERE codigo = ?", (codigo,)
        ).fetchone()
        if not row:
            return (False, f"Código '{codigo}' não encontrado.")
        produto, categoria = row
        status = "sobra" if delta > 0 else "falta"
        agora = datetime.now(tz=_BRT).strftime("%Y-%m-%d %H:%M:%S")
        conn.execute(
            "INSERT INTO divergencias (codigo, produto, categoria, delta, status, cooperado, criado_em) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (codigo, produto, categoria, delta, status, cooperado.strip(), agora),
        )
        conn.execute(
            "INSERT INTO historico_divergencias (codigo, produto, categoria, cooperado, delta, status, criado_em) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (codigo, produto, categoria, cooperado.strip(), delta, status, agora),
        )
        conn.commit()
        sync_db()
        _invalidar_caches_divergencia()
        sinal = "+" if delta > 0 else ""
        nome = cooperado.strip() or "sem cooperado"
        return (True, f"✅ {produto} ({codigo}) → {status} de {sinal}{delta} un. registrada para {nome}.")
    except Exception as e:
        return (False, f"❌ Erro: {_msg_erro_banco(e)}")


def resolver_divergencia(div_id: int):
    """Remove uma divergência específica da lista pelo seu id.
    Se não restar nenhuma outra divergência para o mesmo produto,
    reseta estoque_mestre para status='ok'.
    """
    try:
        conn = get_db()
        row = conn.execute("SELECT codigo FROM divergencias WHERE id = ?", [div_id]).fetchone()
        conn.execute("DELETE FROM divergencias WHERE id = ?", [div_id])
        if row:
            codigo = row[0]
            remaining = conn.execute(
                "SELECT COUNT(*) FROM divergencias WHERE codigo = ?", [codigo]
            ).fetchone()[0]
            if remaining == 0:
                now = datetime.now(tz=_BRT).strftime("%Y-%m-%d %H:%M:%S")
                conn.execute(
                    "UPDATE estoque_mestre SET status = 'ok', diferenca = 0, qtd_fisica = qtd_sistema, ultima_contagem = ? WHERE codigo = ? AND status IN ('falta', 'sobra')",
                    [now, codigo],
                )
        conn.commit()
        sync_db()
        _invalidar_caches_divergencia()
    except Exception as e:
        st.error(f"❌ Erro ao resolver divergência: {_msg_erro_banco(e)}")


@st.cache_data(ttl=60)
def get_divergencias() -> pd.DataFrame:
    """Retorna todas as divergências da tabela dedicada."""
    try:
        conn = get_db()
        rows = conn.execute("""
            SELECT d.id, d.codigo, d.produto, d.categoria, d.delta, d.status,
                   COALESCE(NULLIF(TRIM(d.cooperado), ''), NULLIF(TRIM(e.nota), ''), NULLIF(TRIM(e.observacoes), ''), '') AS cooperado,
                   d.criado_em,
                   e.qtd_sistema
            FROM divergencias d
            LEFT JOIN estoque_mestre e ON d.codigo = e.codigo
            ORDER BY d.criado_em DESC
        """).fetchall()
        return pd.DataFrame(rows, columns=["id", "codigo", "produto", "categoria", "delta", "status", "cooperado", "criado_em", "qtd_sistema"])
    except Exception as _e_db:
        _avisar_erro_banco('divergências', _e_db)
        return pd.DataFrame(columns=["id", "codigo", "produto", "categoria", "delta", "status", "cooperado", "criado_em", "qtd_sistema"])


@st.cache_data(ttl=60)
def get_historico_divergencias() -> pd.DataFrame:
    """Retorna todo o histórico de divergências registradas (nunca apagadas automaticamente)."""
    try:
        conn = get_db()
        rows = conn.execute(
            "SELECT id, codigo, produto, categoria, cooperado, delta, status, criado_em "
            "FROM historico_divergencias ORDER BY criado_em DESC"
        ).fetchall()
        return pd.DataFrame(rows, columns=["id", "codigo", "produto", "categoria", "cooperado", "delta", "status", "criado_em"])
    except Exception as _e_db:
        _avisar_erro_banco('histórico de divergências', _e_db)
        return pd.DataFrame(columns=["id", "codigo", "produto", "categoria", "cooperado", "delta", "status", "criado_em"])


def apagar_historico_divergencia(hist_id: int):
    """Remove um registro específico do histórico."""
    try:
        conn = get_db()
        conn.execute("DELETE FROM historico_divergencias WHERE id = ?", [hist_id])
        conn.commit()
        sync_db()
    except Exception as e:
        st.error(f"❌ Erro ao apagar histórico: {_msg_erro_banco(e)}")


def apagar_todo_historico_divergencias():
    """Apaga todo o histórico de divergências."""
    try:
        conn = get_db()
        conn.execute("DELETE FROM historico_divergencias")
        conn.commit()
        sync_db()
    except Exception as e:
        st.error(f"❌ Erro ao apagar histórico: {_msg_erro_banco(e)}")


# ══════════════════════════════════════════════════════════════════════════════
# BAIXA PARCIAL — mesmo cooperado, mesmo dia (mesma planilha), parte resolvida
# e parte ainda aberta há mais de 1 dia desde a primeira baixa.
# ══════════════════════════════════════════════════════════════════════════════
import json as _json_bp

_BP_STOPWORDS = {"DE", "DA", "DO", "DOS", "DAS", "E"}
_BP_IGNORAR = {"FALTANDO", "SOBRANDO", "INVERTIDO", "TESTE"}


def _bp_norm_coop(nome) -> str:
    """Sem acento, maiúsculas, sem DE/DA/DO/DOS/DAS/E. '' = sem cooperado ou ignorado."""
    s = unicodedata.normalize("NFKD", str(nome or ""))
    s = "".join(c for c in s if not unicodedata.combining(c)).upper()
    palavras = re.findall(r"[A-Z0-9]+", s)
    if not palavras or any(p in _BP_IGNORAR for p in palavras):
        return ""
    return " ".join(p for p in palavras if p not in _BP_STOPWORDS)


_RE_NAO_FRASCO = re.compile(
    r"\b(PULVERIZADOR|SERINGA|BOMBA|REGADOR|GARRAFA|TERMICA|TÉRMICA|COSTAL|"
    r"APLICADOR|DOSADOR|PISTOLA|BALDE PLASTICO|GALAO PLASTICO|CANECA)\b")


def _bp_fmt_qtd(produto, qtd) -> str:
    """Quantidade na embalagem física: baldes (20L), galões (10L), caixas (5L x 4 / nXm)."""
    n = abs(int(qtd or 0))
    nome = str(produto or "").upper()
    # Equipamento/seringa: o "1,5L"/"5ML" do nome é capacidade, não embalagem.
    if _RE_NAO_FRASCO.search(nome):
        return f"{n} un."
    m = re.search(r"(\d+)\s*X\s*(\d+(?:[.,]\d+)?)\s*(L|LT|KG|ML|G)\b", nome)
    if m and int(m.group(1)) > 1:
        por_cx = int(m.group(1))
        cx = n / por_cx
        return f"{n} un. ({cx:g} cx {m.group(1)}x{m.group(2)}) 📦"
    m = re.search(r"(\d+(?:[.,]\d+)?)\s*(L|LT|LTS|KG|ML)\b", nome)
    if m:
        tam = float(m.group(1).replace(",", "."))
        un = m.group(2)
        if un == "ML":
            return f"{n} frasco{'s' if n != 1 else ''} 🧴"
        if tam >= 15:
            return f"{n} balde{'s' if n != 1 else ''} 🪣"
        if tam >= 10:
            return f"{n} {'galões' if n != 1 else 'galão'}"
        if tam == 5:
            emb = "frasco" if un.startswith("L") else "emb."
            emb = (emb + "s") if (n != 1 and emb == "frasco") else emb
            return f"{n} {emb} ({n / 4:g} cx 5x4) 📦"
        if un.startswith("L"):
            return f"{n} frasco{'s' if n != 1 else ''} 🧴"
    return f"{n} un."


@st.cache_data(ttl=60)
def get_baixas_parciais() -> list:
    """Grupos (cooperado normalizado + dia) com ≥1 resolvida e ≥1 aberta, cuja
    primeira baixa foi há mais de 1 dia, e que não foram dispensados.

    Fonte: historico_divergencias (linhas de lançamento, acao vazia). Aberta =
    ainda existe em `divergencias` com o mesmo código + criado_em (mesma regra do
    situacao do camda-mcp). Hora da baixa: log 'apagar' do MCP, ou
    divergencias_baixas (✅ do app); sem registro, conta o próprio lançamento.
    Só leitura (réplica local).
    """
    try:
        conn = get_db()
        hist = conn.execute(
            "SELECT id, codigo, produto, cooperado, delta, status, criado_em "
            "FROM historico_divergencias WHERE COALESCE(acao, '') = ''"
        ).fetchall()
        abertas_rows = conn.execute(
            "SELECT id, codigo, criado_em FROM divergencias"
        ).fetchall()
        apagar_rows = conn.execute(
            "SELECT criado_em, detalhe FROM historico_divergencias WHERE acao = 'apagar'"
        ).fetchall()
        try:
            app_baixas = conn.execute(
                "SELECT codigo, criado_em, baixado_em FROM divergencias_baixas"
            ).fetchall()
        except Exception:
            app_baixas = []
        try:
            dispensados = {
                (str(r[0]), str(r[1]))
                for r in conn.execute("SELECT cooperado, dia FROM baixas_parciais_dispensadas").fetchall()
            }
        except Exception:
            dispensados = set()
    except Exception as _e_db:
        _avisar_erro_banco('baixas parciais', _e_db)
        return []

    # multiconjunto de abertas por (codigo, criado_em) → ids
    abertas: dict = {}
    for _id, cod, cri in abertas_rows:
        abertas.setdefault((str(cod).strip(), str(cri)), []).append(int(_id))

    # hora da baixa por (codigo, criado_em)
    baixa_em: dict = {}
    for quando, det in apagar_rows:
        try:
            ap = _json_bp.loads(det or "{}").get("apagado") or {}
            k = (str(ap.get("codigo", "")).strip(), str(ap.get("criado_em", "")))
            if k[0] and k[1]:
                baixa_em.setdefault(k, []).append(str(quando))
        except Exception:
            continue
    for cod, cri, quando in app_baixas:
        baixa_em.setdefault((str(cod).strip(), str(cri)), []).append(str(quando))

    grupos: dict = {}
    for hid, cod, prod, coop, delta, status, cri in sorted(hist, key=lambda r: (str(r[6]), r[0])):
        chave_coop = _bp_norm_coop(coop)
        cri = str(cri or "")
        if not chave_coop or len(cri) < 10:
            continue
        dia = cri[:10]
        g = grupos.setdefault((chave_coop, dia), {
            "cooperado": " ".join(str(coop).upper().split()), "chave": chave_coop, "dia": dia,
            "resolvidas": [], "abertas": [], "baixas_em": [],
        })
        k = (str(cod).strip(), cri)
        item = {"codigo": str(cod).strip(), "produto": str(prod), "delta": int(delta or 0),
                "status": str(status), "criado_em": cri}
        livres = abertas.get(k) or []
        if livres:
            item["div_id"] = livres.pop(0)
            g["abertas"].append(item)
        else:
            g["resolvidas"].append(item)
            quandos = baixa_em.get(k) or []
            g["baixas_em"].append(min(quandos) if quandos else cri)

    agora = datetime.now(tz=_BRT).replace(tzinfo=None)
    saida = []
    for (chave, dia), g in grupos.items():
        if not g["resolvidas"] or not g["abertas"] or (chave, dia) in dispensados:
            continue
        try:
            primeira = datetime.strptime(min(g["baixas_em"])[:19], "%Y-%m-%d %H:%M:%S")
        except (ValueError, TypeError):
            continue
        if agora - primeira < timedelta(days=1):
            continue
        g["primeira_baixa"] = primeira.strftime("%Y-%m-%d %H:%M:%S")
        saida.append(g)
    saida.sort(key=lambda g: g["dia"], reverse=True)
    return saida


def dispensar_baixa_parcial(chave_coop: str, dia: str) -> None:
    """'ok, está certo assim' — o grupo some do alerta."""
    try:
        conn = get_db()
        conn.execute(
            "INSERT OR IGNORE INTO baixas_parciais_dispensadas (cooperado, dia, dispensado_em) VALUES (?, ?, ?)",
            [chave_coop, dia, datetime.now(tz=_BRT).strftime("%Y-%m-%d %H:%M:%S")],
        )
        conn.commit()
        sync_db()
    except Exception as e:
        try:
            get_db().rollback()
        except Exception:
            pass
        st.error(f"❌ Erro ao dispensar alerta: {_msg_erro_banco(e)}")
    get_baixas_parciais.clear()


def _bp_outras_abertas(ids_resolver: list) -> list:
    """Divergências abertas do MESMO grupo (cooperado normalizado + dia) das que
    vão ser resolvidas, fora elas mesmas. Lê só a réplica local."""
    df = get_divergencias()
    if df.empty:
        return []
    ids_set = {int(i) for i in ids_resolver}
    sel = df[df["id"].astype(int).isin(ids_set)]
    chaves = {(_bp_norm_coop(r["cooperado"]), str(r["criado_em"])[:10]) for _, r in sel.iterrows()}
    chaves = {c for c in chaves if c[0]}
    if not chaves:
        return []
    out = []
    for _, r in df.iterrows():
        if int(r["id"]) in ids_set:
            continue
        if (_bp_norm_coop(r["cooperado"]), str(r["criado_em"])[:10]) in chaves:
            out.append({"id": int(r["id"]), "codigo": str(r["codigo"]), "produto": str(r["produto"]),
                        "delta": int(r["delta"] or 0)})
    return out


def _bp_registrar_baixas(ids_resolver: list) -> None:
    """Guarda a hora da baixa (✅ do app) antes de resolver: lê primeiro, grava em lote."""
    df = get_divergencias()
    if df.empty:
        return
    sel = df[df["id"].astype(int).isin({int(i) for i in ids_resolver})]
    if sel.empty:
        return
    agora = datetime.now(tz=_BRT).strftime("%Y-%m-%d %H:%M:%S")
    try:
        conn = get_db()
        for _, r in sel.iterrows():
            conn.execute(
                "INSERT INTO divergencias_baixas (codigo, cooperado, criado_em, baixado_em) VALUES (?, ?, ?, ?)",
                [str(r["codigo"]), str(r["cooperado"] or ""), str(r["criado_em"]), agora],
            )
        conn.commit()
    except Exception:
        try:
            get_db().rollback()
        except Exception:
            pass


def _render_baixas_parciais() -> None:
    """Card '⚠️ Baixa parcial' no topo da aba Divergências."""
    grupos = get_baixas_parciais()
    if not grupos:
        return
    for g in grupos:
        try:
            dia_br = datetime.strptime(g["dia"], "%Y-%m-%d").strftime("%d/%m/%Y")
        except ValueError:
            dia_br = g["dia"]

        def _linhas(itens, cor):
            return "".join(
                f'<div style="font-size:0.78rem;color:var(--c-text-2);padding:2px 0;">'
                f'<b style="color:var(--c-text);">{_hx(i["codigo"])}</b> · {_hx(i["produto"])} · '
                f'<span style="color:{cor};font-weight:700;">{_hx(_bp_fmt_qtd(i["produto"], i["delta"]))}</span></div>'
                for i in itens
            )

        _bp_key = re.sub(r"[^A-Za-z0-9]+", "_", f"bp_ok_{g['chave']}_{g['dia']}")
        _bp_box = st.container(key=f"{_bp_key}_box")
        _bp_box.markdown(
            f'<div style="background:var(--c-surface-2);border-left:4px solid #FFB020;border-radius:12px;'
            f'padding:12px 16px;margin:4px 0 6px;">'
            f'<div style="display:flex;justify-content:space-between;flex-wrap:wrap;gap:6px;">'
            f'<span style="color:#FFB020;font-weight:700;font-size:0.9rem;">⚠️ Baixa parcial — {_hx(g["cooperado"])}</span>'
            f'<span style="color:var(--c-muted);font-size:0.72rem;">lançado em {dia_br}</span></div>'
            f'<div style="margin-top:8px;font-size:0.7rem;color:var(--c-muted);text-transform:uppercase;letter-spacing:.06em;">'
            f'✅ Baixado ({len(g["resolvidas"])})</div>{_linhas(g["resolvidas"], "#4CC38A")}'
            f'<div style="margin-top:8px;font-size:0.7rem;color:var(--c-muted);text-transform:uppercase;letter-spacing:.06em;">'
            f'⏳ Continua aberto ({len(g["abertas"])})</div>{_linhas(g["abertas"], "#FF5A5A")}'
            f'</div>',
            unsafe_allow_html=True,
        )
        if _bp_box.button("ok, está certo assim", key=_bp_key):
            dispensar_baixa_parcial(g["chave"], g["dia"])
            st.rerun()


_SENHA_HISTORICO = ACCESS_PASSWORD  # mesma senha de acesso ao dashboard


# ══════════════════════════════════════════════════════════════════════════════
# CLASSIFICAÇÃO E PARSING — otimizados
# ══════════════════════════════════════════════════════════════════════════════

_CLASSIFY_RULES = [
    ("HERBICIDAS", ("HERBICIDA",)),
    ("FUNGICIDAS", ("FUNGICIDA",)),
    ("INSETICIDAS", ("INSETICIDA",)),
    ("NEMATICIDAS", ("NEMATICIDA",)),
    ("ADUBOS FOLIARES", ("ADUBO FOLIAR",)),
    ("ADUBOS QUÍMICOS", ("ADUBO Q",)),
    ("ADUBOS CORRETIVOS", ("ADUBO CORRETIVO", "CALCARIO", "CALCÁRIO")),
    ("ÓLEOS", ("OLEO", "ÓLEO")),
    ("SEMENTES", ("SEMENTE",)),
    ("ADJUVANTES", ("ADJUVANTE", "ESPALHANTE")),
    ("MEDICAMENTOS", ("MEDICAMENTO", "VERMIFUGO", "VERMÍFUGO", "VACINA", "ANTIBIOTICO", "ANTIBIÓTICO")),
]

_GRUPO_MAP = {
    "ADUBOS FOLIARES": "ADUBOS FOLIARES",
    "ADUBOS QUIMICOS": "ADUBOS QUÍMICOS",
    "ADUBOS CORRETIVOS": "ADUBOS CORRETIVOS",
    "HERBICIDAS": "HERBICIDAS", "FUNGICIDAS": "FUNGICIDAS",
    "INSETICIDAS": "INSETICIDAS", "NEMATICIDAS": "NEMATICIDAS",
    "OLEO MINERAL E VEGETAL": "ÓLEOS", "ADJUVANTES": "ADJUVANTES",
    "SEMENTES": "SEMENTES",
    # Veterinários — normaliza para o nome exato da blacklist
    "MEDICAMENTOS": "MEDICAMENTOS",
    "MEDICAMENTOS VETERINÁRIOS": "MEDICAMENTOS",
    "MEDICAMENTOS VETERINARIOS": "MEDICAMENTOS",
    "VACINA AFTOSA": "VACINA AFTOSA",
    "VACINAS DIVERSAS/SOROS": "VACINAS DIVERSAS/SOROS",
    "ANTIBIOTICOS/ANTI-INFLAMATORIO": "ANTIBIOTICOS/ANTI-INFLAMATORIO",
    "ANESTESICO/ANALGESICO/DIURETIC": "ANESTESICO/ANALGESICO/DIURETIC",
    "ANTITOXICOS": "ANTITOXICOS",
    "VERMIFUGOS": "VERMIFUGOS",
    "MOSQUICIDA/CARRAPATICIDA/BERNI": "MOSQUICIDA/CARRAPATICIDA/BERNI",
    "UNGUENTOS/POMADAS": "UNGUENTOS/POMADAS",
    "HOMEOPATICO": "HOMEOPATICO",
    "HORMONIOS LEITEIROS": "HORMONIOS LEITEIROS",
    "TONICO MINERAL/VITAMINAS": "TONICO MINERAL/VITAMINAS",
    "REPRODUCAO ANIMAL": "REPRODUCAO ANIMAL",
    "REPRODUTORES": "REPRODUTORES",
    "IDENTIFICACAO ANIMAL": "IDENTIFICACAO ANIMAL",
    "INOCULANTES P/ SILAGEM": "INOCULANTES P/ SILAGEM",
    "DIETA ANIMAL": "DIETA ANIMAL",
    "RATICIDAS": "RATICIDAS",
}

_SHORT_PREFIXES = [
    "HERBICIDA ", "FUNGICIDA ", "INSETICIDA ", "NEMATICIDA ",
    "ADUBO FOLIAR ", "ADUBO Q.", "OLEO VEGETAL ", "OLEO MINERAL ",
    "ÓLEO VEGETAL ", "ÓLEO MINERAL ", "ADJUVANTE ", "SEMENTE ",
    "MEDICAMENTO ",
]


def classify_product(name: str) -> str:
    n = name.upper()
    if eh_semente(n):
        return "SEMENTES"
    for cat, keywords in _CLASSIFY_RULES:
        for kw in keywords:
            if kw in n:
                return cat
    return "OUTROS"


def normalize_grupo(grupo: str) -> str:
    return _GRUPO_MAP.get(grupo.strip().upper(), grupo.strip().upper())


def short_name(prod: str) -> str:
    up = prod.upper()
    for p in _SHORT_PREFIXES:
        if up.startswith(p):
            return prod[len(p):].strip()
    return prod


def parse_annotation(nota: str, qtd_sistema: int) -> tuple:
    """Retorna: (qtd_fisica, diferenca, observacao, status_type)"""
    if not nota:
        return (qtd_sistema, 0, "", "ok")
    text = nota.strip()
    if not text or text.lower() in ("nan", "none"):
        return (qtd_sistema, 0, "", "ok")

    tl = _RE_SPACES.sub(" ", text.lower()).strip()

    # FALTA
    m = _RE_FALTA.match(tl)
    if m:
        f = int(m.group(1))
        return (qtd_sistema - f, -f, m.group(2).strip(), "falta")
    m = _RE_FALTA_SHORT.match(tl)
    if m:
        f = int(m.group(1))
        return (qtd_sistema - f, -f, m.group(2).strip(), "falta")

    # SOBRA
    m = _RE_SOBRA.match(tl)
    if m:
        s = int(m.group(1))
        return (qtd_sistema + s, s, m.group(2).strip(), "sobra")
    m = _RE_SOBRA_SHORT.match(tl)
    if m:
        s = int(m.group(1))
        return (qtd_sistema + s, s, m.group(2).strip(), "sobra")

    # Fallback
    m = _RE_FALTA_MID.search(tl)
    if m:
        f = int(m.group(1))
        return (qtd_sistema - f, -f, text, "falta")
    m = _RE_SOBRA_MID.search(tl)
    if m:
        s = int(m.group(1))
        return (qtd_sistema + s, s, text, "sobra")

    return (qtd_sistema, 0, text, "ok")


# ══════════════════════════════════════════════════════════════════════════════
# DETECÇÃO E PARSING DE PLANILHAS
# ══════════════════════════════════════════════════════════════════════════════

def detect_format(df_raw: pd.DataFrame) -> str:
    for i in range(min(10, len(df_raw))):
        vals = [str(v).strip().upper() for v in df_raw.iloc[i].tolist()]
        row_text = " ".join(vals)
        if any(x in row_text for x in ("QTDD - VENDIDA", "QTDD ESTOQUE", "GRUPO DE PRODUTO")):
            return "vendas"
        if "PRODUTO" in vals and any("QUANTIDADE" in v or v == "QTD" for v in vals):
            return "estoque"
    return "desconhecido"


def _find_header(df_raw, check_fn, max_rows=15):
    for i in range(min(max_rows, len(df_raw))):
        vals = [str(v).strip().upper() for v in df_raw.iloc[i].tolist()]
        if check_fn(vals):
            return i
    return None


def parse_estoque_format(df_raw: pd.DataFrame) -> tuple:
    header_idx = _find_header(df_raw, lambda vals: "PRODUTO" in vals and any("QUANTIDADE" in v or v == "QTD" for v in vals))
    if header_idx is None:
        return (False, "Cabeçalho não encontrado. Preciso de 'Produto' e 'Quantidade'.")

    df = df_raw.iloc[header_idx + 1:].copy()
    raw_cols = df_raw.iloc[header_idx].tolist()
    df.columns = [str(c).strip() if c is not None else f"col_{i}" for i, c in enumerate(raw_cols)]

    col_map = {}
    for c in df.columns:
        cu = c.upper().strip()
        if cu == "PRODUTO" and "produto" not in col_map:
            col_map["produto"] = c
        elif ("QUANTIDADE" in cu or cu == "QTD") and "qtd" not in col_map:
            col_map["qtd"] = c
        elif cu in ("CÓDIGO", "CODIGO", "COD") and "codigo" not in col_map:
            col_map["codigo"] = c
        elif ("OBS" in cu or "NOTA" in cu or "DIFEREN" in cu or "ANOTA" in cu) and "nota" not in col_map:
            col_map["nota"] = c

    if "produto" not in col_map or "qtd" not in col_map:
        return (False, f"Colunas: {list(df.columns)} — falta 'Produto' ou 'Quantidade'.")

    # Procura coluna de nota em colunas restantes
    if "nota" not in col_map:
        used = set(col_map.values())
        for c in df.columns:
            if c not in used:
                sample = df[c].dropna().astype(str).head(20)
                if sample.apply(lambda x: bool(_RE_ALPHA.search(x)) and x.upper() not in ("NAN", "NONE", "")).any():
                    col_map["nota"] = c
                    break

    records = []
    col_prod = col_map["produto"]
    col_qtd = col_map["qtd"]
    col_cod = col_map.get("codigo")
    col_nota = col_map.get("nota")

    for _, row in df.iterrows():
        produto = str(row.get(col_prod, "")).strip()
        if not produto or produto.upper() in ("NAN", "NONE", "TOTAL", "PRODUTO", "ROLLUP"):
            continue

        try:
            raw_val = row.get(col_qtd)
            if pd.isna(raw_val):
                continue
            qtd_sistema = int(float(raw_val))
            if qtd_sistema <= 0:
                continue
        except (ValueError, TypeError):
            continue

        codigo = ""
        if col_cod:
            codigo = str(row.get(col_cod, "")).strip()
            if codigo.upper() in ("NAN", "NONE", ""):
                codigo = ""
        if not codigo:
            codigo = "AUTO_" + _RE_NON_ALNUM.sub("", produto.upper())[:20]

        nota_raw = ""
        if col_nota:
            nota_raw = str(row.get(col_nota, "")).strip()
            if nota_raw.upper() in ("NAN", "NONE"):
                nota_raw = ""
            if _RE_ONLY_NUMBER.match(nota_raw):
                nota_raw = ""

        categoria = classify_product(produto)
        qtd_fisica, diferenca, obs, status = parse_annotation(nota_raw, qtd_sistema)

        records.append({
            "codigo": codigo, "produto": produto, "categoria": categoria,
            "qtd_sistema": qtd_sistema, "qtd_fisica": qtd_fisica,
            "diferenca": diferenca, "nota": obs, "status": status,
        })

    return (True, records) if records else (False, "Nenhum dado válido na planilha de estoque.")


def parse_vendas_format(df_raw: pd.DataFrame) -> tuple:
    header_idx = _find_header(
        df_raw,
        lambda vals: "PRODUTO" in vals and ("QTDD" in " ".join(vals) or "VENDIDA" in " ".join(vals))
    )
    if header_idx is None:
        return (False, "Cabeçalho não encontrado no formato vendas.", [])

    df = df_raw.iloc[header_idx + 1:].copy()
    raw_cols = df_raw.iloc[header_idx].tolist()
    df.columns = [str(c).strip() if c is not None else f"col_{i}" for i, c in enumerate(raw_cols)]

    col_grupo = col_produto = col_qtd_vendida = col_qtd_estoque = col_nota = None

    for c in df.columns:
        cu = c.upper().strip()
        if "GRUPO" in cu and not col_grupo:
            col_grupo = c
        elif cu == "PRODUTO" and not col_produto:
            col_produto = c
        elif "VENDIDA" in cu and not col_qtd_vendida:
            col_qtd_vendida = c
        elif "ESTOQUE" in cu and not col_qtd_estoque:
            col_qtd_estoque = c
        elif ("OBS" in cu or "NOTA" in cu or "ANOTA" in cu) and not col_nota:
            col_nota = c

    if not col_nota:
        for c in df.columns:
            if "CUSTO" in c.upper().strip():
                col_nota = c
                break

    if not col_produto:
        return (False, f"Coluna 'PRODUTO' não encontrada. Colunas: {list(df.columns)}", [])
    if not col_qtd_estoque and not col_qtd_vendida:
        return (False, "Nenhuma coluna de quantidade encontrada.", [])

    records = []
    zerados = []
    current_grupo = "OUTROS"

    for _, row in df.iterrows():
        if col_grupo:
            g = str(row.get(col_grupo, "")).strip()
            if g and g.upper() not in ("NAN", "NONE", ""):
                current_grupo = g

        raw_prod = str(row.get(col_produto, "")).strip()
        if not raw_prod or raw_prod.upper() in ("NAN", "NONE", "ROLLUP"):
            continue

        m = _RE_COD_PROD.match(raw_prod)
        if m:
            codigo, produto = m.group(1).strip(), m.group(2).strip()
        else:
            codigo = "AUTO_" + _RE_NON_ALNUM.sub("", raw_prod.upper())[:20]
            produto = raw_prod

        qtd_sistema = qtd_vendida_val = 0
        if col_qtd_estoque:
            try:
                val = row.get(col_qtd_estoque)
                if pd.notna(val):
                    qtd_sistema = int(float(val))
            except (ValueError, TypeError):
                pass
        if col_qtd_vendida:
            try:
                val = row.get(col_qtd_vendida)
                if pd.notna(val):
                    qtd_vendida_val = int(float(val))
            except (ValueError, TypeError):
                pass

        if qtd_sistema <= 0:
            if qtd_vendida_val > 0:
                zerados.append({
                    "codigo": codigo, "produto": produto,
                    "grupo": normalize_grupo(current_grupo),
                    "qtd_vendida": qtd_vendida_val, "qtd_estoque": 0,
                })
            continue

        nota_raw = ""
        if col_nota:
            nv = str(row.get(col_nota, "")).strip()
            if nv.upper() not in ("NAN", "NONE", "") and not _RE_ONLY_NUMBER.match(nv):
                nota_raw = nv

        categoria = normalize_grupo(current_grupo)
        if categoria in ("OUTROS", ""):
            categoria = classify_product(produto)

        qtd_fisica, diferenca, obs, status = parse_annotation(nota_raw, qtd_sistema)

        records.append({
            "codigo": codigo, "produto": produto, "categoria": categoria,
            "qtd_sistema": qtd_sistema, "qtd_fisica": qtd_fisica,
            "diferenca": diferenca, "nota": obs, "status": status,
            "qtd_vendida": qtd_vendida_val,
        })

    return (True, records, zerados) if records else (False, "Nenhum dado válido na planilha de vendas.", [])


def parse_parcial_estoque(df_raw: pd.DataFrame) -> tuple:
    """Parser para planilha de estoque parcial do TOTVS BI (mini mestre).
    Atualiza apenas qtd_sistema dos produtos presentes. Não mexe em vendas."""
    header_idx = _find_header(
        df_raw,
        lambda vals: "PRODUTO" in vals and any("QUANTIDADE" in v for v in vals),
    )
    if header_idx is None:
        return (False, "Cabeçalho não encontrado. Preciso de colunas 'Produto' e 'QUANTIDADE'.")

    df = df_raw.iloc[header_idx + 1:].copy()
    raw_cols = df_raw.iloc[header_idx].tolist()
    df.columns = [str(c).strip() if c is not None else f"col_{i}" for i, c in enumerate(raw_cols)]

    col_map = {}
    for c in df.columns:
        cu = c.upper().strip()
        if cu in ("CÓDIGO", "CODIGO", "COD", "CÓDIGO") and "codigo" not in col_map:
            col_map["codigo"] = c
        elif cu == "PRODUTO" and "produto" not in col_map:
            col_map["produto"] = c
        elif "QUANTIDADE" in cu and "qtd" not in col_map:
            col_map["qtd"] = c
        elif "CUSTO" in cu and "nota" not in col_map:
            col_map["nota"] = c

    if "produto" not in col_map or "qtd" not in col_map:
        return (False, f"Colunas: {list(df.columns)} — falta 'Produto' ou 'QUANTIDADE'.")

    col_cod = col_map.get("codigo")
    col_prod = col_map["produto"]
    col_qtd = col_map["qtd"]
    col_nota = col_map.get("nota")

    prod_vals = df[col_prod].tolist()
    qtd_vals = df[col_qtd].tolist()
    cod_vals = df[col_cod].tolist() if col_cod else [None] * len(df)
    nota_vals = df[col_nota].tolist() if col_nota else [None] * len(df)

    # O relatório vertical (CAMDA - ESTOQUE COM CUSTO VERTICAL) agrupa por LOCAL
    # (PADRAO, DANIFICADO…): o mesmo código vem em mais de uma linha e o saldo
    # do produto é a SOMA delas (danificado também é estoque da CAMDA). A soma é
    # feita no valor da planilha, antes do int().
    por_codigo: dict = {}
    for produto_raw, raw_val, cod_raw, nota_raw_val in zip(prod_vals, qtd_vals, cod_vals, nota_vals):
        produto = str(produto_raw).strip()
        if not produto or produto.upper() in ("NAN", "NONE", "SUM", "ROLLUP", "TOTAL", "PRODUTO"):
            continue

        try:
            if raw_val is None or pd.isna(raw_val):
                continue
            qtd_val = float(raw_val)
            if qtd_val < 0:
                continue
        except (ValueError, TypeError):
            continue

        codigo = ""
        if col_cod:
            codigo = str(cod_raw).strip()
            if codigo.upper() in ("NAN", "NONE", ""):
                codigo = ""
        if not codigo:
            codigo = "AUTO_" + _RE_NON_ALNUM.sub("", produto.upper())[:20]

        nota_raw = ""
        if col_nota:
            nv = str(nota_raw_val).strip()
            if nv.upper() not in ("NAN", "NONE", "") and not _RE_ONLY_NUMBER.match(nv):
                nota_raw = nv

        item = por_codigo.get(codigo)
        if item is None:
            por_codigo[codigo] = {"produto": produto, "qtd": qtd_val, "nota": nota_raw}
        else:
            item["qtd"] += qtd_val
            item["nota"] = item["nota"] or nota_raw

    records = []
    for codigo, item in por_codigo.items():
        produto = item["produto"]
        qtd_sistema = int(item["qtd"] + 1e-9)
        categoria = classify_product(produto)
        qtd_fisica, diferenca, obs, status = parse_annotation(item["nota"], qtd_sistema)

        records.append({
            "codigo": codigo,
            "produto": produto,
            "categoria": categoria,
            "qtd_sistema": qtd_sistema,
            "qtd_fisica": qtd_fisica,
            "diferenca": diferenca,
            "nota": obs,
            "status": status,
        })

    return (True, records) if records else (False, "Nenhum dado válido na planilha de estoque parcial.")


def read_excel_to_records(uploaded_file) -> tuple:
    try:
        df_raw = pd.read_excel(uploaded_file, sheet_name=0, header=None)
    except Exception as e:
        return (False, f"Erro ao ler arquivo: {_msg_erro_banco(e)}", [])

    fmt = detect_format(df_raw)
    if fmt == "vendas":
        return parse_vendas_format(df_raw)
    elif fmt == "estoque":
        ok, result = parse_estoque_format(df_raw)
        return (ok, result, [])
    else:
        ok, result = parse_estoque_format(df_raw)
        if ok:
            return (ok, result, [])
        ok2, result2, zerados2 = parse_vendas_format(df_raw)
        if ok2:
            return (ok2, result2, zerados2)
        return (False, "Formato não reconhecido.", [])


# ══════════════════════════════════════════════════════════════════════════════
# UPLOADS — batch inserts + sync único no final
# ══════════════════════════════════════════════════════════════════════════════

def upload_mestre(records: list, do_sync: bool = True) -> tuple:
    """Recebe records já parseados (sem re-parsear o arquivo)."""
    try:
        conn = get_db()
        now = datetime.now(tz=_BRT).strftime("%Y-%m-%d %H:%M:%S")

        # Remover produtos ignorados antes de inserir no banco
        records = [r for r in records if not _is_produto_ignorado(r.get("produto", ""))]

        # Preservar divergências existentes antes de limpar o banco
        # Salva status E diferenca para recalcular qtd_fisica após o INSERT
        existing_div = {row[0]: (row[1], row[2]) for row in conn.execute(
            "SELECT codigo, status, diferenca FROM estoque_mestre WHERE status IN ('falta', 'sobra')"
        ).fetchall()}

        n_div = sum(1 for r in records if r.get("status") in ("falta", "sobra"))
        conn.execute("""
            INSERT INTO historico_uploads (data, tipo, arquivo, total_produtos_lote, novos, atualizados, divergentes)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, [now, "MESTRE", "", len(records), len(records), 0, n_div])
        upload_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]

        # No MESTRE a ausência é sempre significativa: o DELETE abaixo troca o
        # estoque inteiro pelo da planilha, então quem não veio saiu de fato.
        # Sem registrar a saída, o produto sumia em silêncio — nenhuma linha em
        # variacao_estoque e, portanto, nenhum alerta de possível transferência.
        ausentes = detectar_ausentes_na_planilha(records, conn)
        detectar_e_registrar_variacoes(records, conn, now, upload_id, ausentes=ausentes)

        # Quem estava no mestre e não veio na planilha (zerou) continua com saldo 0.
        _presentes = {_codigo_key(r["codigo"]) for r in records}
        zerados_mestre = [
            (cod, prod, cat, crit)
            for cod, prod, cat, crit in conn.execute(
                "SELECT codigo, produto, categoria, criado_em FROM estoque_mestre"
            ).fetchall()
            if _codigo_key(cod) not in _presentes
        ]

        conn.execute("DELETE FROM estoque_mestre")

        if zerados_mestre:
            conn.executemany("""
                INSERT INTO estoque_mestre
                    (codigo, produto, categoria, qtd_sistema, qtd_fisica, diferenca, nota, status, ultima_contagem, criado_em)
                VALUES (?, ?, ?, 0, 0, 0, '', 'ok', ?, ?)
            """, [(cod, prod, cat or "", now, crit or now) for cod, prod, cat, crit in zerados_mestre])

        # BATCH INSERT via executemany
        conn.executemany("""
            INSERT INTO estoque_mestre
                (codigo, produto, categoria, qtd_sistema, qtd_fisica, diferenca, nota, status, ultima_contagem, criado_em)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, [
            (r["codigo"], r["produto"], r["categoria"],
             r["qtd_sistema"], r["qtd_fisica"], r["diferenca"],
             r["nota"], r["status"], now, now)
            for r in records
        ])

        # Restaurar status e diferenca de divergência para produtos que já estavam divergentes.
        # qtd_fisica é recalculado como qtd_sistema + diferenca preservada.
        # (só sobrescreve se o novo upload não trouxe uma nova divergência)
        if existing_div:
            conn.executemany(
                """UPDATE estoque_mestre
                   SET status = ?,
                       diferenca = ?,
                       qtd_fisica = qtd_sistema + ?
                   WHERE codigo = ? AND status = 'ok'""",
                [(status, dif, dif, codigo) for codigo, (status, dif) in existing_div.items()
                 if _codigo_key(codigo) in _presentes]  # zerado volta neutro
            )

        # Auto-cachear princípios ativos para todos os produtos do mestre
        _auto_cache_principios_ativos([r["produto"] for r in records], conn)

        conn.commit()
        if do_sync:
            sync_db()  # Sync UMA VEZ no final
        msg = f"✅ Mestre: {len(records)} produtos ({n_div} divergências)"
        if ausentes:
            msg += (
                f" · 🔄 {len(ausentes)} saíram do estoque (ausentes na planilha) — "
                "veja o alerta de possível transferência e a 📋 Contagem"
            )
        return (True, msg)
    except Exception as e:
        return (False, f"❌ Erro: {_msg_erro_banco(e)}")


def upload_parcial(records: list, zerados: list = None, do_sync: bool = True,
                   data_ref: str = None, agora: str = None) -> tuple:
    """Recebe records já parseados e lista opcional de códigos com estoque zerado.

    data_ref: dia de referência das vendas da planilha ("YYYY-MM-DD"); é a
    mesma data passada a save_vendas_historico. Padrão: dia de `agora`.
    agora: timestamp do upload ("YYYY-MM-DD HH:MM:SS", Brasília). Padrão:
    datetime.now(). A extração automática (extracao_totvs.py) passa os dois.
    """
    try:
        conn = get_db()
        now = agora or datetime.now(tz=_BRT).strftime("%Y-%m-%d %H:%M:%S")
        data_ref = data_ref or now[:10]

        # Remover produtos ignorados antes de inserir no banco
        records = [r for r in records if not _is_produto_ignorado(r.get("produto", ""))]

        # Desduplicar por código (manter última ocorrência)
        _seen: dict = {}
        for r in records:
            _seen[r["codigo"]] = r
        records = list(_seen.values())

        # Buscar códigos existentes com snapshot de ciclo (1 query). Lido
        # ANTES de qualquer escrita: depois do 1º INSERT os SELECTs vão ao Turso.
        _rows_mestre = conn.execute(
            "SELECT codigo, qtd_sistema_na_contagem, status_ciclo, qtd_sistema, produto "
            "FROM estoque_mestre"
        ).fetchall()
        existing = {row[0]: (row[1], row[2]) for row in _rows_mestre}
        estado_atual = {row[0]: row[3] for row in _rows_mestre}
        _nome_mestre = {row[0]: row[4] for row in _rows_mestre}

        # Vendido entre o upload anterior e este: a entrada soma de volta.
        _zer_dicts = [z for z in (zerados or []) if isinstance(z, dict)]
        vendas_periodo = vendas_desde_upload_anterior(
            conn,
            {r["codigo"]: r.get("qtd_vendida", 0) for r in list(records) + _zer_dicts},
            data_ref, now,
        )
        # Queda do dia que já baixou a venda antes de ela aparecer (leitura
        # antes da 1ª escrita, pela cota do Turso).
        _ja_baixado = _quedas_sem_venda_do_dia(
            conn,
            [r["codigo"] for r in records
             if int(vendas_periodo.get(_codigo_key(r["codigo"]), 0) or 0) > 0],
            data_ref,
        )
        # Zerados (vieram com estoque 0) que tinham saldo: viram saída em
        # variacao_estoque, como os ausentes do upload de estoque.
        _zer_cods = [z["codigo"] if isinstance(z, dict) else z for z in (zerados or [])]
        ausentes_z = [
            {"codigo": c, "produto": _nome_mestre.get(c) or c,
             "qtd_sistema": int(estado_atual.get(c) or 0)}
            for c in dict.fromkeys(_zer_cods)
            if c in estado_atual and (estado_atual.get(c) or 0) > 0
        ]

        # Detecta produtos que tinham conferência e mudaram qtd_sistema
        invalidar_ciclo = []
        for r in records:
            if r["codigo"] in existing:
                snap, status_c = existing[r["codigo"]]
                if status_c in ("ok", "divergencia") and snap is not None and snap != r["qtd_sistema"]:
                    invalidar_ciclo.append(r["codigo"])

        # Remover produtos que zeraram o estoque
        if zerados:
            codigos_zerados = [z["codigo"] if isinstance(z, dict) else z for z in zerados]
            codigos_remover = [c for c in codigos_zerados if c in existing]
            if codigos_remover:
                _zerar_no_mestre(conn, codigos_remover, now)

        novos_data, update_data = [], []
        for r in records:
            # qtd_sistema aparece duas vezes: uma para atualizar, outra para o CASE de qtd_fisica
            row_data = (
                r["produto"], r["categoria"], r["qtd_sistema"],
                r["qtd_sistema"], r["qtd_fisica"], r["diferenca"],
                r["nota"], r["status"], now, r["codigo"]
            )
            if r["codigo"] in existing:
                update_data.append(row_data)
            else:
                novos_data.append((
                    r["codigo"], r["produto"], r["categoria"],
                    r["qtd_sistema"], r["qtd_fisica"], r["diferenca"],
                    r["nota"], r["status"], now, now
                ))

        n_div = sum(1 for r in records if r["status"] != "ok")
        conn.execute("""
            INSERT INTO historico_uploads (data, tipo, arquivo, total_produtos_lote, novos, atualizados, divergentes)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, [now, "PARCIAL", "", len(records), len(novos_data), len(update_data), n_div])
        upload_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]

        detectar_e_registrar_variacoes(
            records, conn, now, upload_id, include_novos=True,
            estado_atual=estado_atual, ausentes=ausentes_z,
            vendas_periodo=vendas_periodo,
        )

        # BATCH updates e inserts
        # Preserva status, diferenca e qtd_fisica para produtos com divergência existente.
        # qtd_fisica é recalculado como novo qtd_sistema + diferenca preservada, mantendo
        # a quantidade de falta/sobra anotada independente de novos uploads.
        if update_data:
            conn.executemany("""
                UPDATE estoque_mestre SET
                    produto=?, categoria=?, qtd_sistema=?,
                    qtd_fisica = CASE WHEN status IN ('falta', 'sobra') THEN ? + diferenca ELSE ? END,
                    diferenca = CASE WHEN status IN ('falta', 'sobra') THEN diferenca ELSE ? END,
                    nota=?,
                    status = CASE WHEN status IN ('falta', 'sobra') THEN status ELSE ? END,
                    ultima_contagem=?
                WHERE codigo=?
            """, update_data)

        if novos_data:
            conn.executemany("""
                INSERT INTO estoque_mestre
                    (codigo, produto, categoria, qtd_sistema, qtd_fisica, diferenca, nota, status, ultima_contagem, criado_em)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, novos_data)
            # Auto-cachear P.A. para produtos que entraram ou voltaram ao estoque
            _auto_cache_principios_ativos([r[1] for r in novos_data], conn)

        # Invalida ciclo dos produtos que movimentaram
        if invalidar_ciclo:
            ph = ",".join(["?" for _ in invalidar_ciclo])
            conn.execute(f"""
                UPDATE estoque_mestre
                SET status_ciclo = '', qtd_contada_ciclo = NULL,
                    qtd_sistema_na_contagem = NULL, contado_ciclo_em = ''
                WHERE codigo IN ({ph})
            """, invalidar_ciclo)

        # Reposição loja
        n_repo = _detectar_reposicao_batch(records, conn, now)

        popular_contagem(records, upload_id, conn, zerados=zerados)
        n_vend_ct = _incluir_vendas_na_contagem(records, vendas_periodo, estado_atual, conn, now,
                                               ja_baixado=_ja_baixado)

        conn.commit()
        if do_sync:
            sync_db()  # Sync UMA VEZ no final

        parts = [f"✅ Parcial: {len(records)} produtos"]
        if update_data:
            parts.append(f"{len(update_data)} atualizados")
        if novos_data:
            parts.append(f"{len(novos_data)} novos")
        if n_div:
            parts.append(f"{n_div} divergências")
        if n_repo:
            parts.append(f"🏪 {n_repo} para repor na loja")
        if invalidar_ciclo:
            parts.append(f"🔄 {len(invalidar_ciclo)} voltaram pra contagem (movimentaram)")
        if n_vend_ct:
            parts.append(f"🛒 {n_vend_ct} vendidos na lista de contagem (TOTVS ainda sem baixa)")
        return (True, " · ".join(parts))
    except Exception as e:
        return (False, f"❌ Erro: {_msg_erro_banco(e)}")


def _num_eq(a, b) -> bool:
    """Compara valores numéricos com tolerância; None/inválido conta como diferente."""
    try:
        return abs(float(a) - float(b)) < 1e-9
    except (TypeError, ValueError):
        return False


def detectar_ausentes_na_planilha(records: list, conn) -> list:
    """Produtos com saldo no estoque_mestre que NÃO aparecem na planilha.

    O relatório de estoque do BI vem filtrado por "QUANTIDADE EM ESTOQUE > 0":
    o produto que zerou não chega com quantidade 0, ele simplesmente some da
    lista. A ausência é o único sinal de que o produto saiu do estoque — daí
    esta função, usada tanto no preview do upload quanto na escrita.

    Compara por _codigo_key (mesma normalização do resto do app) para não
    marcar como ausente um produto que veio com o código em outro formato
    ("275794.0" vs "275794") e acabar duplicando a linha no mestre.

    Retorna [{codigo, produto, categoria, qtd_sistema}, ...], maior saldo
    primeiro.
    """
    presentes = {_codigo_key(r["codigo"]) for r in records}
    try:
        rows = conn.execute(
            "SELECT codigo, produto, categoria, qtd_sistema FROM estoque_mestre "
            "WHERE qtd_sistema > 0"
        ).fetchall()
    except Exception as _e_db:
        _avisar_erro_banco('produtos ausentes na planilha', _e_db)
        return []
    ausentes = [
        {
            "codigo": codigo,
            "produto": produto,
            "categoria": categoria or "",
            "qtd_sistema": int(qtd or 0),
        }
        for codigo, produto, categoria, qtd in rows
        if _codigo_key(codigo) not in presentes and not _is_produto_ignorado(produto)
    ]
    ausentes.sort(key=lambda a: (-a["qtd_sistema"], str(a["produto"])))
    return ausentes


def _ler_vendas_aguardando(conn, codigos) -> dict:
    """Lê (SÓ leitura, antes de qualquer escrita do upload) o que
    _baixar_vendas_aguardando precisa: codigo -> {vendido, registrado_em,
    qtd_estoque (maior saldo gravado em contagem_itens), confirmado_em}."""
    out: dict = {}
    try:
        for cod, vend, reg in conn.execute(
            "SELECT codigo, vendido, registrado_em FROM contagem_vendas_aguardando"
        ).fetchall():
            if cod in codigos:
                out[cod] = {"vendido": int(vend or 0), "registrado_em": str(reg or ""),
                            "qtd_estoque": None, "confirmado_em": ""}
        if out:
            ph = ",".join("?" * len(out))
            for cod, qtd, st_ci, conf in conn.execute(
                f"SELECT codigo, qtd_estoque, status, COALESCE(confirmado_em, '') "
                f"FROM contagem_itens WHERE codigo IN ({ph})", list(out)
            ).fetchall():
                a = out[cod]
                try:
                    q = int(float(qtd or 0))
                except (TypeError, ValueError):
                    q = 0
                a["qtd_estoque"] = q if a["qtd_estoque"] is None else max(a["qtd_estoque"], q)
                if st_ci in ("certa", "divergencia") and conf:
                    a["confirmado_em"] = max(a["confirmado_em"], str(conf))
    except Exception:
        return {}
    return out


def _baixar_vendas_aguardando(records: list, aguardando: dict, conn, now: str) -> int:
    """A baixa atrasada de uma venda pode chegar pelo upload de ESTOQUE (o
    vertical das 22h), que não passa por popular_contagem. Aplica aqui a mesma
    regra de popular_contagem, só para os códigos com venda aguardando: a queda
    do saldo consome a venda da fila; se o item já foi contado depois da venda
    só acerta o saldo, senão volta a pendente sem o aviso 🛒. Sem isso o app de
    contagem mostrava "sistema 7 − vendeu 1" e mandava contar 6 (a venda era
    descontada duas vezes). `aguardando` vem de _ler_vendas_aguardando.
    Devolve quantas vendas aguardando foram baixadas."""
    if not aguardando:
        return 0
    n = 0
    for r in records:
        cod = r["codigo"]
        ag = aguardando.get(cod)
        if not ag or ag["qtd_estoque"] is None:
            continue
        try:
            novo = int(r["qtd_sistema"] or 0)
        except (TypeError, ValueError):
            continue
        queda = ag["qtd_estoque"] - novo
        if queda <= 0:
            continue
        baixa = min(queda, ag["vendido"])
        resta = ag["vendido"] - baixa
        if queda <= baixa and ag["confirmado_em"] >= ag["registrado_em"]:
            conn.execute(
                "UPDATE contagem_itens SET qtd_estoque = ? WHERE codigo = ?", (novo, cod)
            )
        else:
            conn.execute(
                "UPDATE contagem_itens SET status='pendente', motivo='', qtd_estoque=?, "
                "qtd_divergencia=0, registrado_em=? WHERE codigo=?",
                (novo, now, cod),
            )
        if resta <= 0:
            conn.execute("DELETE FROM contagem_vendas_aguardando WHERE codigo = ?", (cod,))
        else:
            conn.execute(
                "UPDATE contagem_vendas_aguardando SET vendido = ? WHERE codigo = ?", (resta, cod)
            )
        n += 1
    if n:
        _invalidar_cache_contagem()
    return n


def upload_parcial_estoque(records: list, do_sync: bool = True,
                           zerar_ausentes: bool = False, agora: str = None) -> tuple:
    """Mini mestre — atualiza apenas quantidades dos produtos da planilha.
    Não mexe em vendas nem reposição.

    zerar_ausentes=False (padrão): produto que não veio na planilha fica
    intocado — o modo é parcial, a planilha pode ser um recorte.

    zerar_ausentes=True: a planilha é o retrato COMPLETO do estoque, então
    ausência = zerou. Cada ausente vira uma saída em variacao_estoque (o que
    dispara o alerta de possível transferência e a entrada na contagem) e sai
    do estoque_mestre. Quem liga isso é a confirmação explícita do usuário no
    upload, porque num recorte de verdade isso apagaria todo o resto.

    agora: timestamp do upload ("YYYY-MM-DD HH:MM:SS", Brasília). Padrão:
    datetime.now(). A extração do estoque vertical (extracao_totvs.py
    --estoque) passa explícito.
    """
    try:
        _t0 = time.perf_counter()
        conn = get_db()
        now = agora or datetime.now(tz=_BRT).strftime("%Y-%m-%d %H:%M:%S")

        # Remover produtos ignorados antes de inserir no banco
        records = [r for r in records if not _is_produto_ignorado(r.get("produto", ""))]

        # Desduplicar por código (manter última ocorrência)
        _seen: dict = {}
        for r in records:
            _seen[r["codigo"]] = r
        records = list(_seen.values())

        # Scan único: serve para classificar novos/atualizados, pular no-ops
        # e detectar variações (evita 2º full scan)
        existing = {row[0]: row for row in conn.execute(
            "SELECT codigo, qtd_sistema, qtd_fisica, diferenca, nota, status FROM estoque_mestre"
        ).fetchall()}

        # Conferência do ciclo cujo sistema mudou desde a contagem deixa de valer
        # (mesma regra de upload_parcial). Sem isso, uma sobra contada antes da NF
        # de entrada ser lançada ficava no card para sempre, depois de o sistema
        # já ter alcançado o físico.
        invalidar_ciclo = [
            cod for cod, snap, st_c in conn.execute(
                "SELECT codigo, qtd_sistema_na_contagem, status_ciclo FROM estoque_mestre"
            ).fetchall()
            if st_c in ("ok", "divergencia") and snap is not None
            and cod in _seen and not _num_eq(snap, _seen[cod]["qtd_sistema"])
        ]

        ausentes = detectar_ausentes_na_planilha(records, conn) if zerar_ausentes else []
        # Leitura antes da 1ª escrita (cota do Turso): vendas aguardando baixa.
        vendas_aguardando = _ler_vendas_aguardando(conn, _seen)

        novos_data, update_data, update_nota_data, touch_only = [], [], [], []
        for r in records:
            old = existing.get(r["codigo"])
            if old is not None:
                if r["nota"]:
                    # Tem anotação explícita: aplica nova divergência (sobrescreve)
                    update_nota_data.append((
                        r["codigo"], r["qtd_sistema"], r["qtd_fisica"], r["diferenca"],
                        r["nota"], r["status"], now,
                    ))
                else:
                    # Sem anotação: preserva diferenca/qtd_fisica existentes se há divergência.
                    # Simula o CASE do UPDATE em Python: se o resultado seria idêntico ao que
                    # já está no banco, só registra a contagem (touch_only) — evita escrita remota.
                    _, old_qs, old_qf, old_dif, _, old_st = old
                    old_st_n = (old_st or "").strip()
                    if old_st_n in ("falta", "sobra"):
                        noop = (
                            _num_eq(old_qs, r["qtd_sistema"])
                            and _num_eq(old_qf, r["qtd_sistema"] + (old_dif if old_dif is not None else float("nan")))
                        )
                    else:
                        noop = (
                            _num_eq(old_qs, r["qtd_sistema"])
                            and _num_eq(old_qf, r["qtd_fisica"])
                            and _num_eq(old_dif, r["diferenca"])
                            and old_st_n == (r["status"] or "").strip()
                        )
                    if noop:
                        touch_only.append(r["codigo"])
                    else:
                        update_data.append((
                            r["codigo"], r["qtd_sistema"], r["qtd_fisica"],
                            r["diferenca"], r["status"], now,
                        ))
            else:
                novos_data.append((
                    r["codigo"], r["produto"], r["categoria"],
                    r["qtd_sistema"], r["qtd_fisica"], r["diferenca"],
                    r["nota"], r["status"], now, now,
                ))

        n_atualizados = len(update_data) + len(update_nota_data) + len(touch_only)
        n_div = sum(1 for r in records if r["status"] != "ok")
        conn.execute("""
            INSERT INTO historico_uploads (data, tipo, arquivo, total_produtos_lote, novos, atualizados, divergentes)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, [now, "PARCIAL_ESTOQUE", "", len(records), len(novos_data), n_atualizados, n_div])
        upload_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]

        detectar_e_registrar_variacoes(
            records, conn, now, upload_id, include_novos=True,
            estado_atual={c: row[1] for c, row in existing.items()},
            ausentes=ausentes,
        )

        # Os ausentes já viraram saída em variacao_estoque acima; aqui eles
        # ficam com saldo 0. Mesmo tratamento dos zerados em upload_parcial().
        if ausentes:
            _zerar_no_mestre(conn, [a["codigo"] for a in ausentes], now)

        batch_ok = _supports_update_from(conn)

        if update_data:
            if batch_ok:
                chunk_rows = max(1, _BATCH_MAX_PARAMS // 6)
                for chunk in _chunks(update_data, chunk_rows):
                    ph = ", ".join("(?, ?, ?, ?, ?, ?)" for _ in chunk)
                    flat = [v for row in chunk for v in row]
                    conn.execute(f"""
                        UPDATE estoque_mestre AS em SET
                            qtd_sistema = v.qs,
                            qtd_fisica = CASE WHEN em.status IN ('falta', 'sobra') THEN v.qs + em.diferenca ELSE v.qf END,
                            diferenca = CASE WHEN em.status IN ('falta', 'sobra') THEN em.diferenca ELSE v.dif END,
                            status = CASE WHEN em.status IN ('falta', 'sobra') THEN em.status ELSE v.st END,
                            ultima_contagem = v.uc
                        FROM (SELECT column1 AS codigo, column2 AS qs, column3 AS qf,
                                     column4 AS dif, column5 AS st, column6 AS uc
                              FROM (VALUES {ph})) AS v
                        WHERE em.codigo = v.codigo
                    """, flat)
            else:
                conn.executemany("""
                    UPDATE estoque_mestre SET
                        qtd_sistema=?,
                        qtd_fisica = CASE WHEN status IN ('falta', 'sobra') THEN ? + diferenca ELSE ? END,
                        diferenca = CASE WHEN status IN ('falta', 'sobra') THEN diferenca ELSE ? END,
                        status = CASE WHEN status IN ('falta', 'sobra') THEN status ELSE ? END,
                        ultima_contagem=?
                    WHERE codigo=?
                """, [(qs, qs, qf, dif, st_, uc, cod) for cod, qs, qf, dif, st_, uc in update_data])

        if update_nota_data:
            if batch_ok:
                chunk_rows = max(1, _BATCH_MAX_PARAMS // 7)
                for chunk in _chunks(update_nota_data, chunk_rows):
                    ph = ", ".join("(?, ?, ?, ?, ?, ?, ?)" for _ in chunk)
                    flat = [v for row in chunk for v in row]
                    conn.execute(f"""
                        UPDATE estoque_mestre AS em SET
                            qtd_sistema = v.qs, qtd_fisica = v.qf, diferenca = v.dif, nota = v.nt,
                            status = CASE WHEN em.status IN ('falta', 'sobra') THEN em.status ELSE v.st END,
                            ultima_contagem = v.uc
                        FROM (SELECT column1 AS codigo, column2 AS qs, column3 AS qf, column4 AS dif,
                                     column5 AS nt, column6 AS st, column7 AS uc
                              FROM (VALUES {ph})) AS v
                        WHERE em.codigo = v.codigo
                    """, flat)
            else:
                conn.executemany("""
                    UPDATE estoque_mestre SET
                        qtd_sistema=?, qtd_fisica=?, diferenca=?, nota=?,
                        status = CASE WHEN status IN ('falta', 'sobra') THEN status ELSE ? END,
                        ultima_contagem=?
                    WHERE codigo=?
                """, [(qs, qf, dif, nt, st_, uc, cod) for cod, qs, qf, dif, nt, st_, uc in update_nota_data])

        if touch_only:
            # Só registra a data da contagem (1 statement por chunk, não 1 por linha)
            for chunk in _chunks(touch_only, 400):
                ph = ",".join("?" * len(chunk))
                conn.execute(
                    f"UPDATE estoque_mestre SET ultima_contagem=? WHERE codigo IN ({ph})",
                    [now, *chunk],
                )

        if novos_data:
            _insert_many(conn, "estoque_mestre", [
                "codigo", "produto", "categoria", "qtd_sistema", "qtd_fisica",
                "diferenca", "nota", "status", "ultima_contagem", "criado_em",
            ], novos_data)
            # Auto-cachear P.A. para produtos que entraram ou voltaram ao estoque
            _auto_cache_principios_ativos([r[1] for r in novos_data], conn)

        for chunk in _chunks(invalidar_ciclo, 400):
            ph = ",".join("?" * len(chunk))
            conn.execute(f"""
                UPDATE estoque_mestre
                SET status_ciclo = '', qtd_contada_ciclo = NULL,
                    qtd_sistema_na_contagem = NULL, contado_ciclo_em = ''
                WHERE codigo IN ({ph})
            """, chunk)

        n_baixadas = _baixar_vendas_aguardando(records, vendas_aguardando, conn, now)

        conn.commit()
        _t1 = time.perf_counter()
        if do_sync:
            sync_db()
        logging.info(
            "parcial_estoque: %d linhas | %d alterados, %d com nota, %d novos, %d sem mudança, "
            "%d ausentes zerados | escrita=%.2fs sync=%.2fs",
            len(records), len(update_data), len(update_nota_data), len(novos_data),
            len(touch_only), len(ausentes), _t1 - _t0, time.perf_counter() - _t1,
        )

        parts = [f"✅ Parcial Estoque: {len(records)} produtos"]
        if n_atualizados:
            parts.append(f"{n_atualizados} atualizados")
        if novos_data:
            parts.append(f"{len(novos_data)} novos")
        if n_div:
            parts.append(f"{n_div} divergências")
        if invalidar_ciclo:
            parts.append(f"🔄 {len(invalidar_ciclo)} voltaram pra contagem (movimentaram)")
        if n_baixadas:
            parts.append(f"🛒 {n_baixadas} vendas da contagem baixadas pelo TOTVS")
        if ausentes:
            parts.append(
                f"🔄 {len(ausentes)} saíram do estoque (ausentes na planilha) — "
                "veja o alerta de possível transferência e a 📋 Contagem"
            )
        return (True, " · ".join(parts))
    except Exception as e:
        try:  # conexão compartilhada: não deixa transação de escrita aberta
            get_db().rollback()
        except Exception:
            pass
        return (False, f"❌ Erro: {_msg_erro_banco(e)}")


def popular_contagem(records: list, upload_id: int, conn, zerados: list = None) -> None:
    """Mantém itens pendentes anteriores e atualiza/insere todos os itens do upload.

    - Se o produto já existe na lista (mesmo código): só volta para 'pendente' (com
      qtd_estoque/registrado_em novos) quando o saldo do upload é DIFERENTE do
      qtd_estoque gravado no item. Saldo igual = nada muda (status, motivo,
      registrado_em ficam como estão) — senão a extração de hora em hora reabria
      todo item já contado.
    - Se é produto novo: insere normalmente.
    - Itens pendentes não presentes no novo upload permanecem até serem confirmados.
    - zerados: itens com qtd_estoque=0 da planilha que devem aparecer na contagem (ex: Vantacor zerado).
    """
    now = datetime.now(tz=_BRT).strftime("%Y-%m-%d %H:%M:%S")
    itens_novos = [
        (upload_id, r["codigo"], r["produto"], r["categoria"],
         r["qtd_sistema"], "pendente", "", 0, now)
        for r in records
    ]
    # Inclui todos os itens zerados da planilha
    if zerados:
        for z in zerados:
            categoria = z.get("grupo", z.get("categoria", ""))
            itens_novos.append((
                upload_id, z["codigo"], z["produto"], categoria,
                0, "pendente", "", 0, now
            ))
    if not itens_novos:
        return

    # 1 query para buscar todos os códigos existentes de uma vez
    codigos = [item[1] for item in itens_novos]
    ph = ",".join(["?"] * len(codigos))
    # codigo -> saldos gravados (pode haver mais de uma linha por código)
    existentes: dict = {}
    conferido_em: dict = {}  # codigo -> confirmado_em do item já contado
    for cod, qtd, st_ci, conf in conn.execute(
        f"SELECT codigo, qtd_estoque, status, COALESCE(confirmado_em, '') "
        f"FROM contagem_itens WHERE codigo IN ({ph})", codigos
    ).fetchall():
        existentes.setdefault(cod, []).append(qtd)
        if st_ci in ("certa", "divergencia") and conf:
            conferido_em[cod] = max(conferido_em.get(cod, ""), str(conf))

    # Vendas já listadas cujo saldo o TOTVS ainda não tinha baixado.
    aguardando: dict = {}
    try:
        for cod, vend, reg in conn.execute(
            "SELECT codigo, vendido, registrado_em FROM contagem_vendas_aguardando"
        ).fetchall():
            aguardando[cod] = [int(vend or 0), str(reg or "")]
    except Exception:
        aguardando = {}
    aguardando_mudou: dict = {}

    def _mudou(antigo, novo) -> bool:
        try:
            return abs(float(antigo or 0) - float(novo or 0)) > 1e-9
        except (TypeError, ValueError):
            return True

    update_data, insert_data, so_saldo = [], [], []
    for item in itens_novos:
        uid, codigo, produto, categoria, qtd_estoque, status, motivo, qtd_div, reg_em = item
        if codigo in existentes:
            # Saldo igual ao gravado → não mexe em nada.
            if any(_mudou(q, qtd_estoque) for q in existentes[codigo]):
                ag = aguardando.get(codigo)
                try:
                    queda = int(float(max(existentes[codigo]) or 0)) - int(qtd_estoque or 0)
                except (TypeError, ValueError):
                    queda = 0
                if ag and queda > 0:
                    # É a baixa (atrasada) de uma venda que já entrou na lista.
                    baixa = min(queda, ag[0])
                    ag[0] -= baixa
                    aguardando_mudou[codigo] = ag
                    if (queda <= baixa and conferido_em.get(codigo, "") >= ag[1]):
                        # Já foi contado depois da venda: só acerta o saldo.
                        so_saldo.append((qtd_estoque, codigo))
                        continue
                update_data.append((uid, produto, categoria, qtd_estoque, reg_em, codigo, qtd_estoque))
        else:
            insert_data.append(item)

    if so_saldo:
        conn.executemany(
            "UPDATE contagem_itens SET qtd_estoque = ? WHERE codigo = ?", so_saldo
        )
    for cod, (vend, _reg) in aguardando_mudou.items():
        if vend <= 0:
            conn.execute("DELETE FROM contagem_vendas_aguardando WHERE codigo = ?", (cod,))
        else:
            conn.execute(
                "UPDATE contagem_vendas_aguardando SET vendido = ? WHERE codigo = ?", (vend, cod)
            )

    if update_data:
        conn.executemany("""
            UPDATE contagem_itens
            SET upload_id = ?, produto = ?, categoria = ?, qtd_estoque = ?,
                status = 'pendente', motivo = '', qtd_divergencia = 0, registrado_em = ?
            WHERE codigo = ? AND qtd_estoque != ?
        """, update_data)
    if insert_data:
        conn.executemany("""
            INSERT INTO contagem_itens
                (upload_id, codigo, produto, categoria, qtd_estoque, status, motivo, qtd_divergencia, registrado_em)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, insert_data)


def _invalidar_cache_contagem() -> None:
    """Invalida o cache em session_state da aba Contagem."""
    st.session_state.pop("_ct_df_cache", None)


def get_contagem_itens() -> "pd.DataFrame":
    # Cache em session_state: evita hit no banco em reruns onde nenhum dado mudou.
    # Invalidado explicitamente por _invalidar_cache_contagem() após escritas.
    if "_ct_df_cache" in st.session_state:
        return st.session_state["_ct_df_cache"]

    conn = get_db()
    # CTE para obter o cooperado mais recente de cada código, sem subconsulta correlacionada
    rows = conn.execute("""
        WITH last_div AS (
            SELECT UPPER(TRIM(codigo)) AS cod,
                   cooperado,
                   ROW_NUMBER() OVER (
                       PARTITION BY UPPER(TRIM(codigo))
                       ORDER BY criado_em DESC
                   ) AS rn
            FROM divergencias
        )
        SELECT ci.id, ci.upload_id, ci.codigo, ci.produto, ci.categoria, ci.qtd_estoque,
               ci.status, ci.motivo, ci.qtd_divergencia, ci.registrado_em,
               COALESCE(
                   NULLIF(TRIM(em.observacoes), ''),
                   NULLIF(TRIM(em.nota), ''),
                   ld.cooperado,
                   ''
               ) AS observacoes
        FROM contagem_itens ci
        LEFT JOIN estoque_mestre em ON UPPER(TRIM(em.codigo)) = UPPER(TRIM(ci.codigo))
        LEFT JOIN last_div ld ON ld.cod = UPPER(TRIM(ci.codigo)) AND ld.rn = 1
        ORDER BY ci.categoria, ci.produto
    """).fetchall()
    cols = ["id", "upload_id", "codigo", "produto", "categoria", "qtd_estoque",
            "status", "motivo", "qtd_divergencia", "registrado_em", "observacoes"]
    df = pd.DataFrame(rows, columns=cols) if rows else pd.DataFrame(columns=cols)
    st.session_state["_ct_df_cache"] = df
    return df


def atualizar_item_contagem(
    item_id: int, status: str, motivo: str = "",
    qtd_divergencia: int = 0, codigo: str = "", qtd_sistema: int = 0,
    tipo_div: str = "falta", confirmar_apenas: bool = False
) -> bool:
    """Atualiza item da contagem e reflete em estoque_mestre. Retorna True se atualizou estoque."""
    conn = get_db()
    now = datetime.now(tz=_BRT).strftime("%Y-%m-%d %H:%M:%S")
    rows_afetadas = 0

    # qtd_estoque passa a ser o saldo do sistema no momento da confirmação:
    # é contra ele que popular_contagem decide se o item reabre no próximo upload
    # (Parcial Estoque e upload do mestre não atualizam contagem_itens).
    conn.execute(
        "UPDATE contagem_itens SET status=?, motivo=?, qtd_divergencia=?, confirmado_em=?, "
        "qtd_estoque = COALESCE((SELECT em.qtd_sistema FROM estoque_mestre em "
        "WHERE em.codigo = contagem_itens.codigo), qtd_estoque) "
        "WHERE id=?",
        [status, motivo, qtd_divergencia, now, item_id]
    )

    if codigo:
        if status == "divergencia":
            if tipo_div == "sobra":
                qtd_fisica = qtd_sistema + qtd_divergencia
                diferenca = qtd_divergencia
                status_estoque = "sobra"
            else:
                qtd_fisica = max(0, qtd_sistema - qtd_divergencia)
                diferenca = qtd_fisica - qtd_sistema
                status_estoque = "falta"
            cur = conn.execute("""
                UPDATE estoque_mestre SET
                    status = ?,
                    qtd_fisica = ?,
                    diferenca = ?,
                    nota = ?,
                    observacoes = ?,
                    ultima_contagem = ?
                WHERE codigo = ?
            """, [status_estoque, qtd_fisica, diferenca, motivo, motivo, now, codigo])
            rows_afetadas = getattr(cur, "rowcount", -1)

            # Registra também na tabela divergencias para aparecer na aba Divergências
            # (pula se confirmar_apenas=True, pois a divergência já existe e não deve duplicar)
            if not confirmar_apenas:
                meta = conn.execute(
                    "SELECT produto, categoria FROM estoque_mestre WHERE codigo = ?", [codigo]
                ).fetchone()
                if meta:
                    _prod, _cat = meta
                    _delta = qtd_divergencia if tipo_div == "sobra" else -qtd_divergencia
                    _cooperado = motivo.strip() if motivo else ""
                    conn.execute(
                        "INSERT INTO divergencias (codigo, produto, categoria, delta, status, cooperado, criado_em) VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (codigo, _prod, _cat, _delta, status_estoque, _cooperado, now),
                    )
                    conn.execute(
                        "INSERT INTO historico_divergencias (codigo, produto, categoria, cooperado, delta, status, criado_em) VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (codigo, _prod, _cat, _cooperado, _delta, status_estoque, now),
                    )

        elif status == "certa":
            conn.execute("""
                UPDATE estoque_mestre SET
                    status = 'ok',
                    qtd_fisica = qtd_sistema,
                    diferenca = 0,
                    nota = '',
                    ultima_contagem = ?
                WHERE codigo = ? AND status IN ('falta', 'sobra')
            """, [now, codigo])
            # Remove da tabela de divergências para sair da lista do cooperado na aba Divergências
            conn.execute("DELETE FROM divergencias WHERE codigo = ?", [codigo])

    # Atualiza inventário cíclico (status_ciclo em estoque_mestre + histórico inventario_cicli)
    if codigo and status in ("certa", "divergencia"):
        try:
            meta = conn.execute(
                "SELECT produto, categoria FROM estoque_mestre WHERE codigo = ?", [codigo]
            ).fetchone()
            if meta:
                _prod_nome, _cat = meta
                data_hoje = datetime.now(tz=_BRT).strftime("%Y-%m-%d")
                if status == "certa":
                    qtd_contada_hist = float(qtd_sistema)
                    status_ciclo = "ok"
                else:
                    if tipo_div == "sobra":
                        qtd_contada_hist = float(qtd_sistema + qtd_divergencia)
                    else:
                        qtd_contada_hist = float(max(0, qtd_sistema - qtd_divergencia))
                    status_ciclo = "divergencia"
                # Atualiza campos do cíclico em estoque_mestre
                conn.execute("""
                    UPDATE estoque_mestre
                    SET status_ciclo=?, qtd_contada_ciclo=?, qtd_sistema_na_contagem=?, contado_ciclo_em=?
                    WHERE codigo=?
                """, (status_ciclo, qtd_contada_hist, float(qtd_sistema), now, codigo))
                # Grava no histórico de contagem
                _cicli_upsert(conn, data_hoje, codigo, _prod_nome, _cat,
                              float(qtd_sistema), qtd_contada_hist, now)
        except Exception:
            pass

    # Só commit local — não chama sync_db() aqui para evitar que o pull
    # do Turso sobrescreva o write antes de ele ser confirmado no remoto.
    conn.commit()
    _invalidar_cache_contagem()
    if codigo and status in ("certa", "divergencia"):
        _invalidar_caches_divergencia()
    return rows_afetadas != 0


def limpar_contagem() -> None:
    """Apaga todos os itens da contagem atual."""
    conn = get_db()
    conn.execute("DELETE FROM contagem_itens")
    conn.commit()
    _invalidar_cache_contagem()
    sync_db()


def _detectar_reposicao_batch(records: list, conn, now: str) -> int:
    """Detecta reposição em batch. Acumula qtd_vendida para pendências existentes."""
    pending = {row[0] for row in conn.execute("SELECT codigo FROM reposicao_loja WHERE reposto = 0").fetchall()}
    to_insert = []
    to_update = []  # (qtd_adicional, codigo) para produtos já pendentes

    for r in records:
        qtd_v = r.get("qtd_vendida", 0)
        if qtd_v <= 0:
            continue
        cat = str(r.get("categoria", "")).strip().upper()
        if cat in CATEGORIAS_EXCLUIDAS_REPOSICAO:
            continue
        if r["codigo"] in pending:
            to_update.append((qtd_v, r["codigo"]))
        else:
            to_insert.append((r["codigo"], r["produto"], r["categoria"], qtd_v, now))
            pending.add(r["codigo"])

    if to_insert:
        conn.executemany("""
            INSERT INTO reposicao_loja (codigo, produto, categoria, qtd_vendida, criado_em)
            VALUES (?, ?, ?, ?, ?)
        """, to_insert)

    if to_update:
        conn.executemany("""
            UPDATE reposicao_loja
            SET qtd_vendida = qtd_vendida + ?
            WHERE codigo = ? AND reposto = 0
        """, to_update)

    return len(to_insert) + len(to_update)


def vendas_desde_upload_anterior(conn, vendas_novas: dict, data_ref: str, antes_de: str) -> dict:
    """Unidades vendidas ENTRE o upload de estoque anterior e este, por
    _codigo_key — o que a entrada precisa somar de volta (ver _SQL_ENTRADA).

    vendas_historico guarda, por (código, dia de referência), a venda ACUMULADA
    do dia na última planilha que subiu (o upload parcial substitui o valor).
    Então, antes de gravar a planilha nova:
      - mesmo dia de referência: vendido no período = acumulado novo − o que já
        está gravado para o dia (o acumulado no upload anterior);
      - dias INTEIROS entre o upload anterior e o dia desta planilha (ex.: um
        dia que subiu por outro caminho) entram somados.
    O resto do dia do upload anterior, depois dele, não aparece em planilha
    nenhuma com filtro de "hoje" — fica de fora (limite conhecido).

    vendas_novas: {codigo: qtd_vendida acumulada do dia nesta planilha}.
    antes_de: timestamp deste upload ("YYYY-MM-DD HH:MM:SS").
    """
    try:
        row = conn.execute(
            "SELECT MAX(data) FROM historico_uploads WHERE data < ?", (antes_de,)
        ).fetchone()
        dia_ant = str(row[0])[:10] if row and row[0] else None
    except Exception:
        dia_ant = None

    ja: dict = {}
    meio: dict = {}
    try:
        for cod, q in conn.execute(
            "SELECT codigo, SUM(qtd_vendida) FROM vendas_historico "
            "WHERE data_upload = ? GROUP BY codigo", (data_ref,),
        ).fetchall():
            k = _codigo_key(cod)
            ja[k] = ja.get(k, 0) + int(q or 0)
        if dia_ant and dia_ant < data_ref:
            for cod, q in conn.execute(
                "SELECT codigo, SUM(qtd_vendida) FROM vendas_historico "
                "WHERE data_upload > ? AND data_upload < ? GROUP BY codigo",
                (dia_ant, data_ref),
            ).fetchall():
                k = _codigo_key(cod)
                meio[k] = meio.get(k, 0) + int(q or 0)
    except Exception as _e_db:
        logging.getLogger("camda").warning("vendas do período: %s", _e_db)

    out = dict(meio)
    for cod, q in (vendas_novas or {}).items():
        k = _codigo_key(cod)
        out[k] = out.get(k, 0) + max(0, int(q or 0) - ja.get(k, 0))
    return {k: v for k, v in out.items() if v > 0}


def _entrada_calc(delta: int, vendido) -> int:
    """Entrada = saldo novo − saldo anterior + vendas do período, SÓ quando o
    saldo subiu. Saldo parado/em queda = 0 (o saldo do TOTVS pode ainda não
    ter baixado a venda do período). vendido None = upload sem
    vendas (planilha só de estoque): vale o delta."""
    delta = int(delta)
    if delta <= 0:
        return 0
    return delta + (int(vendido) if vendido is not None else 0)


def detectar_e_registrar_variacoes(records: list, conn, now: str, upload_id: int,
                                   include_novos: bool = False, estado_atual: dict = None,
                                   ausentes: list = None, vendas_periodo: dict = None):
    """Registra em variacao_estoque o que mudou entre o estoque atual e o
    upload.

    `ausentes` cobre o ponto cego do loop sobre `records`: produto que SUMIU da
    planilha. No relatório do BI o filtro é "QUANTIDADE EM ESTOQUE > 0", então
    quem zerou não vem com quantidade 0 — some da lista. Sem uma saída
    (delta < 0) gravada aqui, checar_saidas_sem_venda() não tem o que cruzar e
    o alerta de possível transferência nunca dispara. Cada ausente vira uma
    saída de qtd_anterior → 0. Quem chama decide quando a ausência é
    significativa (MESTRE sempre; parcial só quando o usuário confirma).

    `vendas_periodo` ({_codigo_key: un}, de vendas_desde_upload_anterior) é o
    que vendeu entre o upload anterior e este. Com ele cada linha grava
    `vendido_periodo` e `entrada` = delta + vendido quando o saldo subiu: chegou
    100 e vendeu 30 no meio do caminho → delta +70, entrada 100. Saldo parado ou
    em queda → entrada 0 (venda que não baixou o estoque não é entrada). Com
    saldo parado e venda no período a linha é gravada como 'verificado' (só
    registro de venda: o aviso do Telegram lista o que vendeu).
    None = upload sem vendas: vendido_periodo NULL e entrada = max(delta, 0).
    """
    if estado_atual is None:
        estado_atual = {
            row[0]: row[1]
            for row in conn.execute("SELECT codigo, qtd_sistema FROM estoque_mestre").fetchall()
        }
    def _vend(cod):
        if vendas_periodo is None:
            return None
        return int(vendas_periodo.get(_codigo_key(cod), 0))

    variacoes = []

    def _add(cod, produto, qtd_ant, qtd_nova):
        delta = qtd_nova - qtd_ant
        vend = _vend(cod)
        entrada = _entrada_calc(delta, vend)
        if delta == 0 and not vend:
            return
        variacoes.append((
            cod, produto, qtd_ant, qtd_nova, delta, now, upload_id,
            "pendente" if delta != 0 else "verificado",
            vend, entrada,
        ))

    for r in records:
        cod = r["codigo"]
        qtd_nova = r["qtd_sistema"]
        qtd_ant = estado_atual.get(cod)
        if qtd_ant is not None:
            _add(cod, r["produto"], qtd_ant, qtd_nova)
        elif include_novos and qtd_nova > 0:
            _add(cod, r["produto"], 0, qtd_nova)
    for a in (ausentes or []):
        qtd_ant = int(a.get("qtd_sistema") or 0)
        if qtd_ant <= 0:
            continue
        _add(a["codigo"], a["produto"], qtd_ant, 0)
    if variacoes:
        _insert_many(conn, "variacao_estoque", [
            "codigo", "produto", "qtd_anterior", "qtd_atual",
            "delta", "detectado_em", "upload_id", "status",
            "vendido_periodo", "entrada",
        ], variacoes)
        get_variacoes.clear()
        get_variacoes_pendentes_count.clear()
        checar_saidas_sem_venda.clear()
    return len(variacoes)


@st.cache_data(ttl=60)
def get_variacoes(apenas_pendentes: bool = False) -> pd.DataFrame:
    cols = ["id", "codigo", "produto", "qtd_anterior", "qtd_atual", "delta", "detectado_em", "status"]
    try:
        query = "SELECT id, codigo, produto, qtd_anterior, qtd_atual, delta, detectado_em, status FROM variacao_estoque"
        if apenas_pendentes:
            query += " WHERE status = 'pendente'"
        query += " ORDER BY detectado_em DESC LIMIT 200"
        rows = get_db().execute(query).fetchall()
        return pd.DataFrame(rows, columns=cols)
    except Exception as _e_db:
        _avisar_erro_banco('variações de estoque', _e_db)
        return pd.DataFrame(columns=cols)


def marcar_variacao_verificada(variacao_id: int):
    try:
        conn = get_db()
        conn.execute("UPDATE variacao_estoque SET status = 'verificado' WHERE id = ?", (variacao_id,))
        conn.commit()
        sync_db()
        get_variacoes.clear()
        get_variacoes_pendentes_count.clear()
        checar_saidas_sem_venda.clear()
    except Exception as e:
        st.error(f"❌ Erro: {_msg_erro_banco(e)}")


def limpar_variacoes_pendentes() -> int:
    try:
        conn = get_db()
        n = conn.execute(
            "SELECT COUNT(*) FROM variacao_estoque WHERE status = 'pendente'"
        ).fetchone()[0]
        conn.execute("UPDATE variacao_estoque SET status = 'verificado' WHERE status = 'pendente'")
        conn.commit()
        sync_db()
        get_variacoes.clear()
        get_variacoes_pendentes_count.clear()
        checar_saidas_sem_venda.clear()
        return n
    except Exception:
        return 0


@st.cache_data(ttl=60)
def get_variacoes_pendentes_count() -> int:
    try:
        row = get_db().execute("SELECT COUNT(*) FROM variacao_estoque WHERE status = 'pendente'").fetchone()
        return row[0] if row else 0
    except Exception:
        return 0


# ══════════════════════════════════════════════════════════════════════════════
# VALIDADE — salvar/carregar lotes no banco
# ══════════════════════════════════════════════════════════════════════════════

def save_validade_lotes(df: pd.DataFrame) -> bool:
    """Substitui todos os lotes de validade no banco pela nova planilha."""
    try:
        conn = get_db()
        now = datetime.now(tz=_BRT).strftime("%Y-%m-%d %H:%M:%S")
        conn.execute("DELETE FROM validade_lotes")
        rows = []
        for _, r in df.iterrows():
            fab = r["FABRICACAO"].strftime("%Y-%m-%d") if pd.notna(r["FABRICACAO"]) else ""
            venc = r["VENCIMENTO"].strftime("%Y-%m-%d") if pd.notna(r["VENCIMENTO"]) else ""
            rows.append((
                str(r.get("FILIAL", "")),
                str(r["GRUPO"]),
                str(r["PRODUTO"]),
                str(r["LOTE"]),
                fab,
                venc,
                int(r["QUANTIDADE"]),
                float(r["VALOR"]),
                now,
            ))
        conn.executemany("""
            INSERT INTO validade_lotes
                (filial, grupo, produto, lote, fabricacao, vencimento, quantidade, valor, uploaded_em)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, rows)
        conn.commit()
        # Fora da transação do upload: se o histórico falhar, a validade já está salva.
        try:
            lotes_historico.sincronizar(conn)
        except Exception as e:
            st.toast(f"⚠️ Validade salva, mas o histórico de lotes falhou: {_msg_erro_banco(e)}")
        sync_db()
        get_validade_lotes.clear()
        get_validade_upload_date.clear()
        get_produtos_parados.clear()
        get_esquecidos_com_validade.clear()
        get_giro_ruptura_grupos.clear()
        return True
    except Exception as e:
        st.error(f"❌ Erro ao salvar validade: {_msg_erro_banco(e)}")
        return False


@st.cache_data(ttl=1800)
def get_validade_lotes() -> pd.DataFrame:
    """Carrega todos os lotes de validade do banco."""
    cols = ["id", "filial", "grupo", "produto", "lote", "fabricacao", "vencimento",
            "quantidade", "valor", "uploaded_em"]
    try:
        rows = get_db().execute(
            "SELECT id, filial, grupo, produto, lote, fabricacao, vencimento, "
            "quantidade, valor, uploaded_em FROM validade_lotes"
        ).fetchall()
        if not rows:
            return pd.DataFrame()
        df = pd.DataFrame(rows, columns=cols)
        df.columns = ["ID", "FILIAL", "GRUPO", "PRODUTO", "LOTE", "FABRICACAO",
                      "VENCIMENTO", "QUANTIDADE", "VALOR", "UPLOADED_EM"]
        df["FABRICACAO"] = pd.to_datetime(df["FABRICACAO"], errors="coerce")
        df["VENCIMENTO"] = pd.to_datetime(df["VENCIMENTO"], errors="coerce")
        df["QUANTIDADE"] = pd.to_numeric(df["QUANTIDADE"], errors="coerce").fillna(0).astype(int)
        df["VALOR"] = pd.to_numeric(df["VALOR"], errors="coerce").fillna(0.0)
        return df
    except Exception as _e_db:
        _avisar_erro_banco('lotes de validade', _e_db)
        return pd.DataFrame()


@st.cache_data(ttl=1800)
def get_validade_upload_date() -> str:
    """Retorna a data do último upload de validade, ou string vazia."""
    try:
        row = get_db().execute(
            "SELECT uploaded_em FROM validade_lotes ORDER BY id DESC LIMIT 1"
        ).fetchone()
        return row[0] if row else ""
    except Exception:
        return ""


# Validade menos de N dias depois da fabricação = lote suspeito (mesma regra do
# MCP, `motivosLoteSuspeito` em camda-mcp/src/abas.ts — mude os dois juntos).
_VALIDADE_MIN_DIAS = 60
_RE_COD_VALIDADE = re.compile(r"^\s*([A-Z0-9\-]{3,20})\s*[-–]\s*.+$", re.IGNORECASE)


def motivos_lote_suspeito(lote, fabricacao, vencimento) -> list:
    """Por que conferir o lote no carimbo: lote "AUTO…" (gerado pelo sistema)
    ou validade menos de 60 dias depois da fabricação (ou antes dela)."""
    out = []
    if str(lote or "").strip().upper().startswith("AUTO"):
        out.append("lote AUTO (gerado pelo sistema)")
    fab, ven = pd.to_datetime(fabricacao, errors="coerce"), pd.to_datetime(vencimento, errors="coerce")
    if pd.notna(fab) and pd.notna(ven):
        d = (ven.normalize() - fab.normalize()).days
        if d <= 0:
            out.append("validade igual ou antes da fabricação")
        elif d < _VALIDADE_MIN_DIAS:
            out.append(f"validade só {d} dias depois da fabricação")
    return out


@st.cache_data(ttl=60)
def get_alertas_validade() -> dict:
    """Divergências abertas (com cooperado) e recados ativos do Mural por grupo
    de códigos irmãos, para marcar ao lado de cada lote na aba 📅 Validade.
    Recado conta quando o texto cita um código do produto (4+ dígitos).
    Mesma regra do MCP (ver_validade)."""
    conn = get_db()
    vazio = {"grupo": {}, "nome_grupos": {}, "div": {}, "div_nome": {}, "rec": {}}
    try:
        nomes = conn.execute("SELECT codigo, produto FROM estoque_mestre").fetchall()
        divs = conn.execute("""
            SELECT d.codigo, d.produto, d.delta, d.status,
                   COALESCE(NULLIF(TRIM(d.cooperado), ''), NULLIF(TRIM(e.nota), ''), NULLIF(TRIM(e.observacoes), ''), '')
            FROM divergencias d LEFT JOIN estoque_mestre e ON d.codigo = e.codigo
        """).fetchall()
        recs = conn.execute(
            "SELECT id, texto FROM mural_recados WHERE COALESCE(arquivado, 0) = 0"
        ).fetchall()
    except Exception as _e_db:
        _avisar_erro_banco("divergências e recados (marcas da Validade)", _e_db)
        return vazio
    grupo = _grupos_codigos_irmaos(conn, [(c, p) for c, p in nomes] + [(r[0], r[1]) for r in divs])
    gid = lambda c: grupo.get(_codigo_key(c), f"cod:{_codigo_key(c)}")
    nome_grupos: dict = {}
    for c, p in nomes:
        nome_grupos.setdefault(_nome_validade_key(p), set()).add(gid(c))
    div: dict = {}
    div_nome: dict = {}
    for cod, prod, delta, status, coop in divs:
        delta = int(delta or 0)
        tipo = str(status or "") or ("falta" if delta < 0 else "sobra")
        txt = f"{tipo} de {abs(delta)}" + (f" — {coop}" if coop else "")
        for m in (div.setdefault(gid(cod), []), div_nome.setdefault(_nome_validade_key(prod), [])):
            if txt not in m:
                m.append(txt)
    rec: dict = {}
    for rid, texto in recs:
        texto = str(texto or "")
        curto = texto if len(texto) <= 120 else texto[:117] + "..."
        for tok in set(re.findall(r"\b\d{4,}\b", texto)):
            lst = rec.setdefault(gid(tok), [])
            if (rid, curto) not in lst:
                lst.append((rid, curto))
    return {"grupo": grupo, "nome_grupos": nome_grupos, "div": div, "div_nome": div_nome, "rec": rec}


def alertas_do_lote(alertas: dict, produto_validade: str) -> tuple:
    """(divergências, recados) do produto de um lote de validade_lotes
    ("100235440 - NOME" ou só "NOME")."""
    nk = _nome_validade_key(produto_validade)
    gids = set(alertas["nome_grupos"].get(nk, set()))
    m = _RE_COD_VALIDADE.match(str(produto_validade or ""))
    if m:
        ck = _codigo_key(m.group(1))
        gids.add(alertas["grupo"].get(ck, f"cod:{ck}"))
    divs = list(alertas["div_nome"].get(nk, []))
    recs = []
    for g in gids:
        divs += [d for d in alertas["div"].get(g, []) if d not in divs]
        recs += [r for r in alertas["rec"].get(g, []) if r not in recs]
    return divs, recs


# ══════════════════════════════════════════════════════════════════════════════
# TREEMAP — otimizado com list join em vez de concatenação
# ══════════════════════════════════════════════════════════════════════════════

def sort_categorias(cats):
    mx = len(CATEGORIA_PRIORITY)
    return sorted(cats, key=lambda c: (_CAT_PRIORITY_MAP.get(c, mx), c))


# ══════════════════════════════════════════════════════════════════════════════
# MAPA VISUAL DO ARMAZÉM
# ══════════════════════════════════════════════════════════════════════════════

def _rack_html(paletes: dict, rua: str, face: str, highlight_keys: set = None) -> str:
    """
    Retorna HTML do grid de um rack com drag-and-drop.
    Ao soltar, injeta 'from|to' num st.text_input escondido no DOM pai
    via React nativeInputValueSetter (funciona com allow-same-origin).
    """
    COLUNAS = 13
    NIVEIS  = 4
    hl = highlight_keys or set()

    col_heads = '<div class="mr-row"><div class="mr-lvl"></div>'
    for c in range(1, COLUNAS + 1):
        col_heads += f'<div class="mr-chd">C{c}</div>'
    col_heads += '</div>'

    rows_html = ""
    for nivel in range(NIVEIS, 0, -1):
        rows_html += '<div class="mr-row">'
        rows_html += f'<div class="mr-lvl">N{nivel}</div>'
        for col in range(1, COLUNAS + 1):
            pk = f"{rua}-{face}-C{col}-N{nivel}"
            pk_j = pk.replace("'", "\\'")
            if pk in paletes:
                info    = paletes[pk]
                produto = info.get("produto", "")
                qtd     = info.get("quantidade", "")
                unidade = info.get("unidade", "")
                cor     = info.get("cor", "#4CC38A")
                bg      = "#FFB020" if pk in hl else cor
                nome_c  = short_name(produto)          # nome comercial sem categoria
                short   = (nome_c[:9] + "…") if len(nome_c) > 10 else nome_c
                qty_str = f"{qtd} {unidade}".strip() if qtd is not None else ""
                rows_html += (
                    f'<div class="mr-cell occ" draggable="true"'
                    f' style="background:{bg};color:var(--c-text);"'
                    f' title="↕ Arraste · {produto} — {qty_str}"'
                    f' ondragstart="dStart(event,\'{pk_j}\')"'
                    f' ondragover="event.preventDefault()"'
                    f' ondrop="dDrop(event,\'{pk_j}\')">'
                    f'<span class="mr-pname">{short}</span>'
                    f'<span class="mr-qty">{qty_str}</span>'
                    f'</div>'
                )
            else:
                rows_html += (
                    f'<div class="mr-cell emp" title="{pk}"'
                    f' ondragover="dOver(event,this)"'
                    f' ondragleave="dLeave(this)"'
                    f' ondrop="dDrop(event,\'{pk_j}\')">'
                    f'·</div>'
                )
        rows_html += '</div>'

    js = """<script>
function dStart(e,pk){
  e.dataTransfer.setData('text/plain',pk);
  e.dataTransfer.effectAllowed='move';
  e.currentTarget.style.opacity='0.4';
  setTimeout(()=>e.currentTarget.style.opacity='1',0);
}
function dOver(e,el){e.preventDefault();el.classList.add('dt');}
function dLeave(el){el.classList.remove('dt');}
function dDrop(e,tgt){
  e.preventDefault();
  document.querySelectorAll('.dt').forEach(c=>c.classList.remove('dt'));
  var src=e.dataTransfer.getData('text/plain');
  if(!src||src===tgt)return;
  try{
    var inp=window.parent.document.querySelector('input[placeholder="__rack_dnd__"]');
    if(inp){
      var setter=Object.getOwnPropertyDescriptor(
        window.parent.HTMLInputElement.prototype,'value').set;
      setter.call(inp,src+'|'+tgt);
      inp.dispatchEvent(new Event('input',{bubbles:true}));
    }
  }catch(err){console.warn('dnd signal:',err);}
}
</script>"""
    # Roda em iframe: os tokens --c-* chegam via iframe_compat.html.
    css = """<style>
body{margin:0;background:var(--c-surface);}
.mr-wrap{background:var(--c-surface);border-radius:var(--r-card);padding:12px 14px;overflow-x:auto;font-family:monospace;}
.mr-row{display:flex;gap:3px;margin-bottom:3px;align-items:center;}
.mr-lvl{width:22px;color:var(--c-faint);font-size:0.6rem;font-weight:700;text-align:right;flex-shrink:0;padding-right:4px;}
.mr-chd{width:54px;color:var(--c-muted);font-size:0.55rem;text-align:center;flex-shrink:0;}
.mr-cell{width:54px;height:48px;border-radius:5px;display:flex;flex-direction:column;
  align-items:center;justify-content:center;flex-shrink:0;
  border:1px solid rgba(255,255,255,0.07);}
.mr-cell.emp{background:var(--c-surface-2);color:var(--c-label);border-color:var(--c-line-2);border-style:dashed;font-size:1rem;cursor:default;}
.mr-cell.occ{cursor:grab;transition:filter .15s,opacity .15s;}
.mr-cell.occ:hover{filter:brightness(0.95);}
.mr-cell.occ:active{cursor:grabbing;}
.mr-cell.dt{background:var(--c-info)!important;color:#111111!important;border:2px dashed var(--c-info)!important;}
.mr-pname{font-size:0.48rem;font-weight:700;text-align:center;line-height:1.2;
  word-break:break-word;padding:0 2px;max-width:52px;overflow:hidden;}
.mr-qty{font-size:0.42rem;opacity:.75;margin-top:1px;}
</style>"""
    return f'{css}{js}<div class="mr-wrap">{col_heads}{rows_html}</div>'


_ALL_RACKS = ["R1", "R2", "R3", "R4", "R5", "R6", "R7", "R8", "R9", "R10"]


def render_mapa_visual(conn):
    st.subheader("🏭 Mapa Visual do Armazém")

    # ── Seletores de rack, face e modo de visualização ────────────────────────
    col_r, col_f, col_m = st.columns([2, 3, 3])
    with col_r:
        rua = st.selectbox("Rack", _ALL_RACKS, key="mv_rua")
    with col_f:
        face_label = st.radio(
            "Face", ["A — Frente", "B — Fundo"],
            horizontal=True, key="mv_face",
        )
        face = face_label[0]   # "A" ou "B"
    with col_m:
        modo = st.radio(
            "Modo", ["📋 Vista 2D", "🧊 Vista 3D"],
            horizontal=True, key="mv_modo",
        )

    # ── Busca inteligente (todas as ruas) ─────────────────────────────────────
    _est_rows = conn.execute(
        "SELECT produto FROM estoque_mestre ORDER BY produto"
    ).fetchall()
    est_prod_names = [r[0] for r in _est_rows if r[0]]

    search_prod = st.selectbox(
        "🔍 Buscar produto no armazém (todas as ruas)",
        options=est_prod_names,
        index=None,
        key="mv_search",
        placeholder="Digite o nome do produto…",
    )

    if search_prod:
        resultados = buscar_produto_todas_ruas(conn, search_prod)
        if resultados:
            st.success(
                f"**{len(resultados)}** posição(ões) encontrada(s) para *{search_prod}*:"
            )
            for loc in resultados:
                face_label_r = "Frente" if loc["face"] == "A" else "Fundo"
                qty_str = f"{loc['quantidade']} {loc['unidade']}".strip() if loc["quantidade"] is not None else ""
                st.markdown(
                    f'<div style="background:var(--c-line);border:1px solid var(--c-info);border-radius:8px;'
                    f'padding:8px 14px;margin-bottom:4px;display:flex;gap:16px;align-items:center;">'
                    f'<span style="color:var(--c-info);font-weight:700;font-size:0.85rem;">🏷 {loc["rua"]}-{loc["face"]}</span>'
                    f'<span style="color:var(--c-text-2);font-size:0.75rem;">{face_label_r}</span>'
                    f'<span style="color:var(--c-text);font-size:0.8rem;">📍 Coluna {loc["coluna"]}, Nível {loc["nivel"]}</span>'
                    f'<span style="color:var(--c-muted);font-size:0.75rem;">{qty_str}</span>'
                    f'</div>',
                    unsafe_allow_html=True,
                )
        else:
            st.warning(f"Nenhuma posição encontrada para *{search_prod}* no armazém.")

    # ── Carrega paletes e produtos ────────────────────────────────────────────
    paletes       = get_paletes_rack(conn, rua, face)
    produtos      = get_produtos_mapa(conn)
    todos_paletes = get_todos_paletes(conn)
    prod_map = {p["nome"]: p for p in produtos}

    # Destaca células do produto buscado no rack atual
    hl_keys: set = set()
    if search_prod:
        hl_keys = {
            loc["pos_key"]
            for loc in buscar_produto_todas_ruas(conn, search_prod)
            if loc["rua"] == rua and loc["face"] == face
        }

    # ── Mapa visual — 2D ou 3D ────────────────────────────────────────────────
    n_occ = len(paletes)
    st.markdown(
        f"**Rack {rua}-{face}** — {n_occ} de 52 posições ocupadas "
        f"({round(n_occ / 52 * 100)}%)"
    )

    if "3D" in modo:
        # ── Input oculto para receber clicks do Three.js ──────────────────────
        # Reduzido a altura zero via CSS inline; JS injeta o pos_key via React
        _3d_click_raw = st.session_state.get("mv_3d_click_raw", "")
        if _3d_click_raw:
            st.session_state["mv_selected"] = _3d_click_raw
            st.session_state["mv_3d_click_raw"] = ""
        st.markdown(
            "<style>div[data-testid='stTextInput']:has(input[placeholder='__rack_3d_click__'])"
            "{height:0!important;min-height:0!important;overflow:hidden!important;"
            "visibility:hidden!important;margin:0!important;padding:0!important;}</style>",
            unsafe_allow_html=True,
        )
        st.text_input("", key="mv_3d_click_raw", placeholder="__rack_3d_click__",
                      label_visibility="collapsed")
        render_rack_3d(paletes, produtos, rua, face,
                       height=560, highlight_keys=hl_keys)
    else:
        import iframe_compat as _stc
        _stc.html(_rack_html(paletes, rua, face, hl_keys), height=295, scrolling=False)

    # ── Mover palete ──────────────────────────────────────────────────────────
    _ocp_this = sorted(
        [f"{k} — {v['produto']}" for k, v in paletes.items()]
    )
    _ocp_all = sorted(
        [f"{k} — {v['produto']}" for k, v in todos_paletes.items()]
    )
    with st.expander("↔️ Mover palete para outro rack", expanded=False):
        _use_all = st.checkbox("Mostrar paletes de todos os racks", key="mv_all_racks",
                               value=not bool(_ocp_this))
        _opts = _ocp_all if (_use_all or not _ocp_this) else _ocp_this
        mv1, mv2, mv3, mv4, mv5 = st.columns([3, 2, 2, 2, 2])
        with mv1:
            _orig_sel = st.selectbox("De (origem)", _opts, key="qmv_orig",
                                     help="Posição atual do palete")
        _orig_pk = _orig_sel.split(" — ")[0].strip() if _orig_sel else ""
        _all_ruas  = _ALL_RACKS
        _all_faces = ["A","B"]
        with mv2:
            _dest_rua  = st.selectbox("Rack destino", _all_ruas,  key="qmv_rua",
                                      index=_all_ruas.index(rua))
        with mv3:
            _dest_face = st.selectbox("Face destino", _all_faces, key="qmv_face",
                                      index=_all_faces.index(face))
        with mv4:
            _dest_col  = st.selectbox("Coluna", list(range(1, 14)), key="qmv_col")
        with mv5:
            _dest_niv  = st.selectbox("Nível", [4,3,2,1], key="qmv_niv",
                                      format_func=lambda n: f"N{n}")
        _dest_pk   = f"{_dest_rua}-{_dest_face}-C{_dest_col}-N{_dest_niv}"
        _dest_info = todos_paletes.get(_dest_pk)
        if _dest_info:
            st.warning(f"Destino **{_dest_pk}** ocupado por *{_dest_info['produto']}* → será feito **swap**.")
        else:
            st.caption(f"Destino **{_dest_pk}** — vazio.")
        if st.button("↔️ Confirmar movimentação", key="qmv_btn",
                     disabled=(not _orig_pk or _orig_pk == _dest_pk)):
            try:
                mover_palete(conn, _orig_pk, _dest_pk)
                sync_db()
                st.success(f"✅ Palete movido: **{_orig_pk}** → **{_dest_pk}**.")
                st.rerun()
            except Exception as _e:
                st.error(str(_e))

    st.markdown("---")

    # ── Sincronizar quantidades com estoque_mestre ────────────────────────────
    with st.expander("🔄 Sincronizar quantidades com o Estoque", expanded=False):
        st.caption(
            "Atualiza a quantidade de cada palete no mapa com o valor atual de "
            "**qtd_sistema** do estoque mestre, casando pelo nome do produto."
        )
        st.caption(
            "Produtos em **múltiplas posições** têm a quantidade do estoque "
            "distribuída proporcionalmente às quantidades já registradas em cada palete "
            "(se todas zeradas, divide igualmente)."
        )
        if st.button("🔄 Sincronizar agora", key="btn_sync_estoque"):
            resultado = sync_quantidades_from_estoque(conn)
            sync_db()
            n   = resultado["atualizadas"]
            sem = resultado["sem_match"]
            if n > 0:
                st.success(f"✅ {n} posição(ões) atualizada(s) com os valores do estoque.")
            else:
                st.info("Nenhuma posição foi atualizada — nenhum produto do mapa encontrado no estoque.")
            if sem:
                st.warning(
                    f"**{len(sem)} produto(s) sem correspondência no estoque** "
                    f"(verifique o nome) — quantidade não alterada:\n\n"
                    + "\n".join(f"- {nome}" for nome in sem)
                )
            if n > 0:
                st.rerun()

    st.markdown("---")

    # ── Dividir produto em paletes ────────────────────────────────────────────
    with st.expander("🔢 Dividir produto em paletes", expanded=False):
        st.caption(
            "Escolha um produto e o tamanho do palete. O sistema calcula quantos paletes "
            "cabem no estoque e sugere posições automaticamente — incluindo gaiolas vazias "
            "quando necessário. Tudo em **unidades inteiras**."
        )
        dp_c1, dp_c2 = st.columns([3, 2])
        with dp_c1:
            dp_prod = st.selectbox(
                "Produto",
                options=est_prod_names,
                index=None,
                key="dp_prod",
                placeholder="Selecione o produto…",
            )
        with dp_c2:
            dp_tam = st.selectbox(
                "Unidades por palete",
                [32, 45, 48],
                key="dp_tam",
                help="Tamanho fixo de cada palete (32, 45 ou 48 unidades)",
            )

        if dp_prod:
            _row = conn.execute(
                "SELECT qtd_sistema FROM estoque_mestre WHERE produto = ?", (dp_prod,)
            ).fetchone()
            total_qty = int(_row[0]) if (_row and _row[0] is not None) else 0

            if total_qty <= 0:
                st.warning("Produto sem estoque no mestre.")
            else:
                # Calcula divisão em paletes inteiros
                _n_cheios = total_qty // dp_tam
                _resto    = total_qty % dp_tam
                dp_paletes_qtd = [dp_tam] * _n_cheios
                if _resto > 0:
                    dp_paletes_qtd.append(_resto)

                _descricao = " + ".join(str(q) for q in dp_paletes_qtd)
                st.info(
                    f"**{total_qty} un** ÷ {dp_tam} = "
                    f"**{len(dp_paletes_qtd)} palete(s):** {_descricao}"
                )

                # Posições existentes do produto no mapa
                _pos_existentes = buscar_produto_todas_ruas(conn, dp_prod)
                _pos_ex_keys    = [p["pos_key"] for p in _pos_existentes]
                _n_ex           = len(_pos_ex_keys)
                _n_needed       = len(dp_paletes_qtd)
                _n_novos        = max(0, _n_needed - _n_ex)

                # Gaiolas vazias para paletes extras
                _pos_novas: list = []
                if _n_novos > 0:
                    _vazias    = get_posicoes_vazias(conn)
                    _pos_novas = _vazias[:_n_novos]
                    if len(_pos_novas) < _n_novos:
                        st.error(
                            f"Não há gaiolas vazias suficientes "
                            f"(precisava de {_n_novos}, encontrou {len(_pos_novas)})."
                        )

                # Plano: posições existentes primeiro, novas depois
                _pos_plano = list(
                    zip(_pos_ex_keys[:_n_needed] + _pos_novas, dp_paletes_qtd)
                )

                # Posições existentes que serão liberadas
                _pos_liberar = _pos_ex_keys[_n_needed:]

                # Preview
                import pandas as _pd_dp
                _df_plano = _pd_dp.DataFrame(
                    [
                        {
                            "Posição": pk,
                            "Qtd (un)": qty,
                            "Situação": "posição existente" if i < _n_ex else "gaiola vazia",
                        }
                        for i, (pk, qty) in enumerate(_pos_plano)
                    ]
                )
                st.dataframe(_df_plano, hide_index=True, use_container_width=True)

                if _pos_liberar:
                    st.warning(
                        f"⚠️ {len(_pos_liberar)} posição(ões) existente(s) do produto "
                        f"serão liberadas (estoque redistribuído): "
                        + ", ".join(_pos_liberar)
                    )
                if _n_novos > 0 and _pos_novas:
                    st.caption(
                        f"🆕 {len(_pos_novas)} gaiola(s) vazia(s) alocada(s) automaticamente."
                    )

                if _pos_plano and st.button(
                    "✅ Aplicar divisão", type="primary", key="dp_apply"
                ):
                    with st.spinner("Alocando paletes…"):
                        _pid = add_produto_mapa(conn, dp_prod, "un")
                        # Libera posições existentes que sobram
                        for _pk_lib in _pos_liberar:
                            delete_palete(conn, _pk_lib)
                        # Cria/atualiza cada palete
                        for _pk, _qty in _pos_plano:
                            upsert_palete(conn, _pk, _pid, float(_qty), "un")
                        sync_db()
                    st.success(
                        f"✅ {len(_pos_plano)} palete(s) de **{dp_prod}** alocado(s) no armazém."
                    )
                    st.rerun()

    st.markdown("---")

    # ── Ações CRUD ────────────────────────────────────────────────────────────
    action_tab_add, action_tab_edit, action_tab_move, action_tab_del, action_tab_prod = st.tabs([
        "➕ Adicionar palete",
        "✏️ Editar palete",
        "↔️ Mover palete",
        "🗑️ Remover palete",
        "📦 Gerenciar produtos",
    ])

    # ── Adicionar ─────────────────────────────────────────────────────────────
    with action_tab_add:
        with st.expander("➕ Alocar produto em uma posição", expanded=False):
            ac1, ac2 = st.columns([2, 2])
            with ac1:
                col_add = st.selectbox("Coluna", list(range(1, 14)), key="add_col")
            with ac2:
                niv_add = st.selectbox("Nível", [4, 3, 2, 1], key="add_niv",
                                       format_func=lambda n: f"N{n} ({'topo' if n==4 else 'chão' if n==1 else str(n)})")

            prod_sel = st.selectbox(
                "Produto",
                options=est_prod_names,
                index=None,
                key="add_prod",
                placeholder="Digite o nome do produto…",
            )

            ac3, ac4 = st.columns([2, 2])
            with ac3:
                unid_default = prod_map.get(prod_sel, {}).get("unidade_pad", "L") if prod_sel else "L"
                qtd_add = st.number_input("Quantidade", min_value=0.0, step=1.0, value=1.0, key="add_qtd")
            with ac4:
                unid_add = st.selectbox("Unidade", ["L", "kg", "un", "cx", "sc", "fardo", "m³"],
                                        index=["L","kg","un","cx","sc","fardo","m³"].index(unid_default)
                                        if unid_default in ["L","kg","un","cx","sc","fardo","m³"] else 0,
                                        key="add_unid")

            pk_add = f"{rua}-{face}-C{col_add}-N{niv_add}"
            if pk_add in paletes:
                st.warning(f"⚠️ Posição **{pk_add}** já está ocupada por *{paletes[pk_add]['produto']}*. "
                           "Use **Editar palete** para substituir.")
            else:
                st.caption(f"Posição selecionada: **{pk_add}** (vazia)")

            if st.button("✅ Salvar palete", key="btn_add", disabled=(not prod_sel)):
                pid = add_produto_mapa(conn, prod_sel, unid_add)
                upsert_palete(conn, pk_add, pid, qtd_add, unid_add)
                sync_db()
                st.success(f"Palete alocado em **{pk_add}**.")
                st.rerun()

    # ── Editar ────────────────────────────────────────────────────────────────
    with action_tab_edit:
        st.markdown("##### Editar palete existente")
        if not paletes:
            st.info("Nenhum palete neste rack.")
        else:
            pos_opts = sorted(paletes.keys())
            pk_edit = st.selectbox("Posição", pos_opts, key="edit_pos",
                                   format_func=lambda k: f"{k} — {paletes[k]['produto']}")
            info_edit = paletes[pk_edit]
            cur_idx_edit = est_prod_names.index(info_edit["produto"]) if info_edit["produto"] in est_prod_names else None
            new_prod = st.selectbox(
                "Produto",
                options=est_prod_names,
                index=cur_idx_edit,
                key="edit_prod",
                placeholder="Digite o nome do produto…",
            )
            ec2, ec3 = st.columns([2, 2])
            with ec2:
                new_qtd = st.number_input("Quantidade", min_value=0.0, step=1.0,
                                          value=float(info_edit["quantidade"] or 1), key="edit_qtd")
            with ec3:
                _unid_opts = ["L", "kg", "un", "cx", "sc", "fardo", "m³"]
                _cur_unid = info_edit["unidade"] or "L"
                new_unid = st.selectbox("Unidade", _unid_opts,
                                        index=_unid_opts.index(_cur_unid) if _cur_unid in _unid_opts else 0,
                                        key="edit_unid")

            if st.button("💾 Salvar alterações", key="btn_edit", disabled=(not new_prod)):
                pid = add_produto_mapa(conn, new_prod, new_unid)
                upsert_palete(conn, pk_edit, pid, new_qtd, new_unid)
                sync_db()
                st.success(f"Palete **{pk_edit}** atualizado.")
                st.rerun()

    # ── Mover ─────────────────────────────────────────────────────────────────
    with action_tab_move:
        st.markdown("##### Mover ou trocar palete")
        if not paletes:
            st.info("Nenhum palete neste rack para mover.")
        else:
            mc1, mc2 = st.columns(2)
            with mc1:
                st.markdown("**Origem** (posição atual)")
                pos_opts = sorted(paletes.keys())
                pk_orig = st.selectbox("Posição de origem", pos_opts, key="move_orig",
                                       format_func=lambda k: f"{k} — {paletes[k]['produto']}")
                all_ruas   = _ALL_RACKS
                all_faces  = ["A", "B"]
            with mc2:
                st.markdown("**Destino**")
                rua_dest  = st.selectbox("Rack destino", all_ruas,  index=all_ruas.index(rua),  key="move_rua_d")
                face_dest = st.selectbox("Face destino", all_faces, index=all_faces.index(face), key="move_face_d")
                col_dest  = st.selectbox("Coluna destino", list(range(1, 14)), key="move_col_d")
                niv_dest  = st.selectbox("Nível destino", [4, 3, 2, 1], key="move_niv_d",
                                         format_func=lambda n: f"N{n}")

            pk_dest = f"{rua_dest}-{face_dest}-C{col_dest}-N{niv_dest}"
            if pk_dest in todos_paletes:
                st.warning(f"Destino **{pk_dest}** está ocupado por *{todos_paletes[pk_dest]['produto']}* — será feito um **swap**.")
            else:
                st.info(f"Destino **{pk_dest}** está vazio.")

            if st.button("↔️ Confirmar movimentação", key="btn_move", disabled=(pk_orig == pk_dest)):
                try:
                    mover_palete(conn, pk_orig, pk_dest)
                    sync_db()
                    st.success(f"Palete movido: **{pk_orig}** → **{pk_dest}**.")
                    st.rerun()
                except ValueError as e:
                    st.error(str(e))

    # ── Remover ───────────────────────────────────────────────────────────────
    with action_tab_del:
        st.markdown("##### Remover palete de uma posição")
        if not paletes:
            st.info("Nenhum palete neste rack.")
        else:
            pos_opts = sorted(paletes.keys())
            pk_del = st.selectbox("Posição", pos_opts, key="del_pos",
                                  format_func=lambda k: f"{k} — {paletes[k]['produto']}")
            info_del = paletes[pk_del]
            st.markdown(
                f'<div style="background:var(--c-line);border:1px solid #FF5A5A44;border-radius:8px;padding:10px 14px;">'
                f'<b style="color:var(--c-crit);">{pk_del}</b> · {info_del["produto"]} · '
                f'{info_del["quantidade"]} {info_del["unidade"]}</div>',
                unsafe_allow_html=True,
            )
            if st.button("🗑️ Confirmar remoção", key="btn_del", type="secondary"):
                delete_palete(conn, pk_del)
                sync_db()
                st.success(f"Posição **{pk_del}** esvaziada.")
                st.rerun()

    # ── Gerenciar produtos ────────────────────────────────────────────────────
    with action_tab_prod:
        st.markdown("##### Cadastro de produtos do mapa")

        pc1, pc2 = st.columns([4, 2])
        with pc1:
            novo_nome = st.text_input("Nome do produto", key="prod_nome")
        with pc2:
            nova_unid = st.selectbox("Unidade padrão", ["L", "kg", "un", "cx", "sc", "fardo", "m³"],
                                     key="prod_unid")
        if st.button("➕ Cadastrar produto", key="btn_add_prod", disabled=not novo_nome.strip()):
            pid = add_produto_mapa(conn, novo_nome.strip(), nova_unid)
            sync_db()
            st.success(f"Produto cadastrado (id: {pid}).")
            st.rerun()

        st.markdown("---")
        if produtos:
            st.markdown("**Produtos cadastrados:**")
            for p in produtos:
                pcol_name, pcol_cor, pcol_del = st.columns([5, 1, 1])
                with pcol_name:
                    st.markdown(
                        f'<span style="display:inline-block;width:12px;height:12px;border-radius:3px;'
                        f'background:{p["cor_hex"] or "#4CC38A"};margin-right:6px;vertical-align:middle;"></span>'
                        f'<b>{_hx(p["nome"])}</b> <span style="color:var(--c-muted);font-size:0.8rem;">({_hx(p["unidade_pad"])})</span>',
                        unsafe_allow_html=True,
                    )
                with pcol_del:
                    if st.button("🗑️", key=f"del_prod_{p['produto_id']}", help=f"Remover {p['nome']}"):
                        delete_produto_mapa(conn, p["produto_id"])
                        sync_db()
                        st.rerun()
        else:
            st.info("Nenhum produto cadastrado ainda.")

    # ── Grid interativo (dois cliques para mover) ─────────────────────────────
    st.markdown("---")
    with st.expander("🖱️ Mover paletes — clique para selecionar e mover", expanded=False):
        st.markdown("""<style>
        div[data-testid="stHorizontalBlock"] div[data-testid="stButton"] > button {
            padding: 3px 1px;
            font-size: 0.52rem;
            min-height: 46px;
            line-height: 1.25;
            white-space: pre-wrap;
        }
        </style>""", unsafe_allow_html=True)

        _picked = st.session_state.get("rack_picked_pk")
        if _picked:
            _p_info = paletes.get(_picked) or todos_paletes.get(_picked)
            _p_nome = _p_info["produto"] if _p_info else _picked
            st.info(
                f"📌 **{_p_nome}** selecionado — clique no destino para mover "
                f"(ou clique nele de novo para desmarcar)"
            )
        else:
            st.caption("👆 Clique em um palete para selecioná-lo, depois clique onde deseja movê-lo.")

        # Cabeçalho C1…C13
        _hcols = st.columns([0.55] + [1.0] * 13)
        for _ci in range(1, 14):
            _hcols[_ci].markdown(
                f"<div style='text-align:center;font-size:0.6rem;color:var(--c-muted);'>C{_ci}</div>",
                unsafe_allow_html=True,
            )

        # Linhas N4 → N1
        for _nivel in range(4, 0, -1):
            _rcols = st.columns([0.55] + [1.0] * 13)
            _rcols[0].markdown(
                f"<div style='text-align:right;font-size:0.65rem;color:var(--c-muted);"
                f"padding-top:10px;padding-right:4px;'>N{_nivel}</div>",
                unsafe_allow_html=True,
            )
            for _ci in range(1, 14):
                _pk = f"{rua}-{face}-C{_ci}-N{_nivel}"
                _col = _rcols[_ci]
                _is_picked = _pk == _picked
                _is_hl     = _pk in hl_keys
                if _pk in paletes:
                    _info  = paletes[_pk]
                    _nc    = short_name(_info.get("produto", ""))
                    _short = (_nc[:5] + "…") if len(_nc) > 5 else _nc
                    _qty   = _info.get("quantidade")
                    _qs    = str(int(_qty)) if (_qty is not None and _qty == int(_qty)) else (str(_qty) if _qty is not None else "")
                    _icon  = "📌" if _is_picked else ("🔍" if _is_hl else "")
                    _lbl   = f"{_icon}{_short}\n{_qs}"
                    if _col.button(_lbl, key=f"gc_{_pk}", use_container_width=True):
                        if _picked and _picked != _pk:
                            try:
                                mover_palete(conn, _picked, _pk)
                                sync_db()
                                st.session_state.rack_picked_pk = None
                                st.toast("✅ Palete movido!", icon="↔️")
                            except Exception as _me:
                                st.error(str(_me))
                            st.rerun()
                        else:
                            st.session_state.rack_picked_pk = None if _is_picked else _pk
                            st.rerun()
                else:
                    if _col.button("·", key=f"gc_{_pk}", use_container_width=True):
                        if _picked and _picked != _pk:
                            try:
                                mover_palete(conn, _picked, _pk)
                                sync_db()
                                st.session_state.rack_picked_pk = None
                                st.toast("✅ Palete movido!", icon="↔️")
                            except Exception as _me:
                                st.error(str(_me))
                            st.rerun()
                        else:
                            st.session_state.rack_picked_pk = None
                            st.rerun()

    # ── Heatmap de ocupação geral — todos os racks ────────────────────────────
    st.markdown("---")
    st.markdown("##### 🗺️ Ocupação Geral — Todos os Racks")

    ocupacao = get_ocupacao_geral(conn)
    total_ocp = sum(v[0] for v in ocupacao.values())
    total_pos = sum(v[1] for v in ocupacao.values())
    st.caption(
        f"Total: **{total_ocp}** paletes alocados de **{total_pos}** posições "
        f"({round(total_ocp / total_pos * 100) if total_pos else 0}%)"
    )

    # Layout reflete a planta baixa:
    # Fileira 1: R1 R2 R3 R4 R5 R6
    # Fileira 2: R7 R8 R9 R10
    _racks_f1 = ["R1", "R2", "R3", "R4", "R5", "R6"]
    _racks_f2 = ["R7", "R8", "R9", "R10", "(vazio)", "(vazio)"]
    _all_hm   = _racks_f1 + _racks_f2  # y-axis: fileira 1 em cima, fileira 2 embaixo

    faces_hm = ["A — Frente", "B — Fundo"]
    z_data, z_text = [], []
    for r in _all_hm:
        row_z, row_t = [], []
        for f in ["A", "B"]:
            if r.startswith("("):
                row_z.append(None)
                row_t.append("")
            else:
                ocp, tot = ocupacao.get((r, f), (0, 52))
                pct = round(ocp / tot * 100) if tot else 0
                row_z.append(pct)
                row_t.append(f"{pct}%\n({ocp}/{tot})")
        z_data.append(row_z)
        z_text.append(row_t)

    fig_hm = go.Figure(
        data=go.Heatmap(
            z=z_data,
            x=faces_hm,
            y=_all_hm,
            colorscale=[[0, "#2E3036"], [0.35, "#FFB020"], [0.70, "#FFB020"], [1, "#4CC38A"]],
            zmin=0, zmax=100,
            text=z_text,
            texttemplate="%{text}",
            showscale=True,
            colorbar=dict(
                title=dict(text="% ocup.", font=dict(color="#C8C9CC")),
                ticksuffix="%",
                len=0.85,
                tickfont=dict(color="#C8C9CC"),
            ),
        )
    )
    # Linha separadora entre fileiras (após R6)
    fig_hm.add_shape(
        type="line",
        x0=-0.5, x1=1.5,
        y0=5.5,  y1=5.5,
        line=dict(color="#3A3C43", width=2, dash="dot"),
    )
    fig_hm.update_layout(
        paper_bgcolor="#1C1D21",
        plot_bgcolor="#1C1D21",
        font=dict(color="#C8C9CC", size=12),
        margin=dict(l=55, r=60, t=30, b=20),
        height=390,
        xaxis=dict(side="top"),
        annotations=[
            dict(x=-0.62, y=2.5,  text="Fileira 1", showarrow=False,
                 font=dict(color="#8E9096", size=10), xref="x", yref="y"),
            dict(x=-0.62, y=8.5,  text="Fileira 2", showarrow=False,
                 font=dict(color="#8E9096", size=10), xref="x", yref="y"),
        ],
    )
    st.plotly_chart(fig_hm, use_container_width=True)


def build_css_treemap(df: pd.DataFrame, filter_cat: str = "TODOS", avarias_map: dict = None, divergencias_map: dict = None, validade_map: dict = None, color_mode: str = "divergencia", sort_fn=None, ctx: str = "", observacoes_map: dict = None, ultima_contagem_map: dict = None) -> str:
    if df.empty:
        return '<div style="color:var(--c-muted);text-align:center;padding:40px;">Nenhum produto para exibir</div>'

    if filter_cat != "TODOS":
        df = df[df["categoria"] == filter_cat]
    if df.empty:
        return '<div style="color:var(--c-muted);text-align:center;padding:40px;">Nenhum produto nesta categoria</div>'

    if avarias_map is None:
        avarias_map = {}
    if divergencias_map is None:
        divergencias_map = {}
    if validade_map is None:
        validade_map = {}
    avarias_map_norm = {_codigo_key(k): v for k, v in avarias_map.items()}
    divergencias_map_norm = {_codigo_key(k): v for k, v in divergencias_map.items()}
    observacoes_map_norm = {_codigo_key(k): v for k, v in (observacoes_map or {}).items()}
    # {codigo: (timestamp_da_ultima_contagem_fisica, dias_desde_ela)} — usado no
    # modo cíclico para nunca perder de vista quando o item foi contado, mesmo
    # depois de a venda invalidar a conferência.
    ultima_contagem_norm = {_codigo_key(k): v for k, v in (ultima_contagem_map or {}).items()}

    from datetime import date as _vdate, datetime as _vdatetime

    def _blink_cls(produto: str) -> str:
        """Retorna a classe CSS de piscado baseada na validade mais próxima do produto."""
        k = str(produto).strip().upper()
        venc = validade_map.get(k)
        if venc is None:
            for mk, mv in validade_map.items():
                if len(k) >= 6 and len(mk) >= 6 and (k in mk or mk in k):
                    venc = mv
                    break
        if venc is None:
            return ""
        try:
            exp = _vdatetime.strptime(str(venc), "%Y-%m-%d").date()
            dias = (exp - _vdate.today()).days
            if dias <= 0:
                return ""
            if dias <= 30:
                return " card-urgent"
            if dias <= 60:
                return " card-expiring"
        except Exception:
            pass
        return ""

    _MONTHS_PT = ["jan","fev","mar","abr","mai","jun","jul","ago","set","out","nov","dez"]

    def _venc_info(produto: str):
        """Retorna (blink_cls, venc_label_html) para o card."""
        k = str(produto).strip().upper()
        venc = validade_map.get(k)
        if venc is None:
            for mk, mv in validade_map.items():
                if len(k) >= 6 and len(mk) >= 6 and (k in mk or mk in k):
                    venc = mv
                    break
        if venc is None:
            return "", ""
        try:
            exp = _vdatetime.strptime(str(venc), "%Y-%m-%d").date()
            dias = (exp - _vdate.today()).days
            if dias <= 0:
                return "", ""
            if dias <= 30:
                blink = " card-urgent"
                color = "#FF5A5A"
            elif dias <= 60:
                blink = " card-expiring"
                color = "#FFB020"
            else:
                return "", ""
            fmt = f"{exp.day:02d}/{_MONTHS_PT[exp.month-1]}/{exp.year}"
            label = (
                f'<div style="margin-top:6px;font-size:9px;font-weight:600;'
                f'font-family:\'IBM Plex Mono\',monospace;letter-spacing:0.4px;'
                f'color:{color};">venc. {fmt}</div>'
            )
            return blink, label
        except Exception:
            return "", ""

    # Agrupar por categoria
    categories = {}
    for _, row in df.iterrows():
        categories.setdefault(row["categoria"], []).append(row)

    # Category badge style map
    _CAT_STYLES = {
        "HERBICIDA":    ("rgba(76,195,138,0.12)",   "#4CC38A"),
        "FUNGICIDA":    ("rgba(123,155,255,0.12)",   "#7B9BFF"),
        "INSETICIDA":   ("rgba(182,156,255,0.12)",   "#B69CFF"),
        "FERTILIZANTE": ("rgba(255,176,32,0.12)",    "#FFB020"),
        "SEMENTE":      ("rgba(255,176,32,0.12)",   "#FFB020"),
        "ACARICIDA":    ("rgba(60,207,191,0.12)",    "#3CCFBF"),
        "ADJUVANTE":    ("rgba(255,255,255,0.12)",  "#C8C9CC"),
        "OUTROS":       ("rgba(255,255,255,0.12)",  "#C8C9CC"),
    }
    _CAT_DEFAULT = ("rgba(255,255,255,0.12)", "#C8C9CC")

    ctx_attr = f' data-ctx="{ctx}"' if ctx else ''

    parts = []
    _sort = sort_fn if sort_fn is not None else sort_categorias
    for cat in _sort(list(categories.keys())):
        rows = categories[cat]
        prods = []

        for r in sorted(rows, key=lambda x: str(x["produto"])):
            qs = int(r["qtd_sistema"])
            qf = int(r["qtd_fisica"]) if pd.notnull(r.get("qtd_fisica")) else qs
            diff = int(r["diferenca"]) if pd.notnull(r.get("diferenca")) else 0
            info = str(qs)

            contagem = str(r.get("ultima_contagem", ""))
            sem_contagem = not contagem or contagem in ("", "nan", "None")

            cod_str = _codigo_key(r["codigo"])

            # Aviso de avarias abertas
            qtd_av = avarias_map_norm.get(cod_str, 0)

            # divergencias_map é a fonte de verdade das divergências ativas:
            # sobrepõe estoque_mestre e, no inventário cíclico, é a única fonte
            # de falta/sobra (ver _diff_efetivo_row). Contar e dar OK apaga as
            # divergências; aberta é porque ninguém desmentiu.
            _div_entries = divergencias_map_norm.get(cod_str)
            total_div_delta = sum(e["delta"] for e in _div_entries) if _div_entries else 0
            if total_div_delta != 0:
                diff = total_div_delta

            # Status → border color, bg, qty color
            if color_mode == "ciclico":
                status_c = str(r.get("status_ciclo", "") or "")
                if status_c in ("ok", "divergencia") or total_div_delta != 0:
                    # Conferido no ciclo, ou pendente com divergência aberta
                    # (que continua valendo): a falta/sobra é a das divergências
                    # abertas (total_div_delta), não a conta do ciclo — ver
                    # _diff_efetivo_row no inventario_ciclico_tab. Deu OK e não
                    # sobrou divergência → verde.
                    diff = total_div_delta
                    if diff < 0:
                        border_color = "#FF5A5A"
                        card_bg = "var(--c-crit-soft)"
                    elif diff > 0:
                        border_color = "#3CCFBF"
                        card_bg = "rgba(60,207,191,0.14)"
                    else:
                        border_color = "#4CC38A"
                        card_bg = "var(--c-ok-soft)"
                    qty_color = border_color
                    card_border = f"border:2px solid {border_color};"
                else:
                    border_color = "#FFB020"
                    card_bg = "var(--c-surface)"
                    qty_color = "var(--c-text)"
                    card_border = "border:1px solid rgba(255,255,255,0.06);border-left:3px solid var(--c-warn);"
            elif qtd_av > 0:
                border_color = "#FFB020"
                card_bg = "var(--c-surface)"
                qty_color = "#FFB020"
                card_border = "border:1px solid rgba(255,255,255,0.06);border-left:3px solid var(--c-warn);"
            elif diff == 0:
                border_color = "#4CC38A"
                card_bg = "var(--c-surface)"
                qty_color = "var(--c-text)"
                card_border = "border:1px solid rgba(255,255,255,0.06);border-left:3px solid var(--c-ok);"
            elif diff < 0:
                border_color = "#FF5A5A"
                card_bg = "var(--c-crit-soft)"
                qty_color = "#FF5A5A"
                card_border = "border:2px solid rgba(255,90,90,0.55);"
            else:
                border_color = "#3CCFBF"
                card_bg = "rgba(60,207,191,0.14)"
                qty_color = "#3CCFBF"
                card_border = "border:2px solid rgba(60,207,191,0.55);"

            # Category badge (ou código do produto no modo cíclico)
            cat_upper = str(r["categoria"]).strip().upper()
            cat_bg_c, cat_fg_c = _CAT_STYLES.get(cat_upper, _CAT_DEFAULT)
            if color_mode == "ciclico":
                cat_badge = (
                    f'<div style="display:inline-flex;align-items:center;gap:5px;'
                    f'font-size:11px;font-family:\'IBM Plex Mono\',monospace;font-weight:600;'
                    f'padding:3px 8px;border-radius:6px;'
                    f'background:rgba(255,255,255,0.07);color:var(--c-text);margin-bottom:10px;flex-shrink:0;">'
                    f'<span style="width:6px;height:6px;border-radius:50%;background:{border_color};flex-shrink:0;"></span>'
                    f'{cod_str}</div>'
                )
            else:
                cat_badge = (
                    f'<div style="display:inline-flex;align-items:center;gap:5px;'
                    f'font-size:9px;text-transform:uppercase;letter-spacing:1.2px;'
                    f'font-weight:600;padding:3px 8px;border-radius:6px;'
                    f'background:{cat_bg_c};color:{cat_fg_c};margin-bottom:10px;flex-shrink:0;">'
                    f'<span style="width:6px;height:6px;border-radius:50%;background:{border_color};flex-shrink:0;"></span>'
                    f'{cat_upper}</div>'
                )

            # Diff / avaria badge (top-right)
            if qtd_av > 0:
                badge_html = (
                    f'<div style="position:absolute;top:10px;right:10px;'
                    f'font-size:10px;font-weight:600;font-family:\'IBM Plex Mono\',monospace;'
                    f'padding:2px 7px;border-radius:6px;'
                    f'background:rgba(255,176,32,0.12);color:var(--c-warn-ink);">⚠ {qtd_av} av.</div>'
                )
            elif diff != 0:
                sign = "▲" if diff > 0 else "▼"
                bdg_bg = "var(--c-ink)"
                bdg_fg = "var(--c-on-ink)"
                badge_html = (
                    f'<div style="position:absolute;top:10px;right:10px;'
                    f'font-size:10px;font-weight:600;font-family:\'IBM Plex Mono\',monospace;'
                    f'padding:2px 7px;border-radius:6px;'
                    f'background:{bdg_bg};color:{bdg_fg};">{sign}{abs(diff)}</div>'
                )
            else:
                badge_html = ""

            # Dashed border overlay for products without stock count
            opacity_style = "opacity:0.55;" if sem_contagem else ""

            # Classe de piscado por validade + label de data (somente para alertas)
            blink_cls, venc_label_html = _venc_info(r["produto"])

            # Label da data de contagem cíclica (só no modo cíclico).
            # Item conferido mostra a data da conferência válida; item pendente
            # mostra a data da ÚLTIMA contagem física (do histórico), porque a
            # venda apaga a conferência mas não apaga o fato de o produto ter
            # sido contado — sem isso não dá para saber em que intervalo uma
            # unidade pode ter sumido.
            ciclo_date_html = ""
            if color_mode == "ciclico":
                _status_c = str(r.get("status_ciclo", "") or "")
                if _status_c in ("ok", "divergencia"):
                    _contado = str(r.get("contado_ciclo_em", "") or "").strip()
                    if _contado and _contado.lower() != "none" and len(_contado) >= 10:
                        _data_fmt = f"{_contado[8:10]}/{_contado[5:7]}"
                        ciclo_date_html = (
                            f'<div style="margin-top:6px;font-size:10px;font-weight:600;'
                            f'font-family:\'IBM Plex Mono\',monospace;letter-spacing:0.3px;'
                            f'color:var(--c-text);">📅 {_data_fmt}</div>'
                        )
                else:
                    _ult = ultima_contagem_norm.get(cod_str)
                    _ult_ts, _ult_dias = (_ult if _ult else ("", None))
                    _ult_ts = str(_ult_ts or "").strip()
                    if _ult_ts and _ult_ts.lower() != "none" and len(_ult_ts) >= 10:
                        if _ult_dias is None:
                            _idade_txt, _idade_cor = "", "rgba(255,255,255,0.45)"
                        elif _ult_dias > 60:
                            _idade_txt, _idade_cor = f" · {_ult_dias}d", "#FF5A5A"
                        elif _ult_dias > 30:
                            _idade_txt, _idade_cor = f" · {_ult_dias}d", "#FFB020"
                        else:
                            _idade_txt, _idade_cor = f" · {_ult_dias}d", "rgba(255,255,255,0.45)"
                        ciclo_date_html = (
                            f'<div style="margin-top:6px;font-size:10px;font-weight:600;'
                            f'font-family:\'IBM Plex Mono\',monospace;letter-spacing:0.3px;'
                            f'color:{_idade_cor};">📅 {_ult_ts[8:10]}/{_ult_ts[5:7]}{_idade_txt}</div>'
                        )
                    else:
                        ciclo_date_html = (
                            '<div style="margin-top:6px;font-size:10px;font-weight:600;'
                            'font-family:\'IBM Plex Mono\',monospace;letter-spacing:0.3px;'
                            'color:var(--c-purple);">📅 nunca contado</div>'
                        )

            # Cooperado(s) com divergência para exibir no popup CSS do card
            cooperado_popup_html = ""
            if cod_str in divergencias_map_norm:
                _coops = []
                for e in divergencias_map_norm[cod_str]:
                    _coop = str(e.get("cooperado") or "").strip()
                    if not _coop or _coop == "—":
                        continue
                    _delta = int(e.get("delta") or 0)
                    _sinal = "▲" if _delta > 0 else "▼" if _delta < 0 else "•"
                    _qtd = abs(_delta)
                    _coops.append((_coop, _qtd, _sinal))
                if _coops:
                    # "Faltando"/"Sobrando" no campo cooperado é status, não nome:
                    # mostra só a quantidade em vez de "Faltando (▼1)".
                    _coops_txt = ", ".join(
                        f"{_s}{_q}" if _n.lower() in _NOMES_INVALIDOS_COOP
                        else f"{_n} ({_s}{_q})"
                        for _n, _q, _s in _coops
                    )
                    cooperado_popup_html = (
                        f'<div style="font-size:0.82rem;font-weight:600;color:var(--c-text);margin-top:6px;'
                        f'border-top:1px solid rgba(255,255,255,0.12);padding-top:6px;">'
                        f'&#x1F464; {_coops_txt}</div>'
                    )

            # Último comentário do app sincronizado (inventario_cicli.observacao)
            obs_popup_html = ""
            if cod_str in observacoes_map_norm:
                _obs_txt, _obs_dt = observacoes_map_norm[cod_str]
                _obs_txt = _esc_html.escape(str(_obs_txt).strip())
                _obs_dt = str(_obs_dt or "").strip()
                _obs_dt_fmt = f"{_obs_dt[8:10]}/{_obs_dt[5:7]}" if len(_obs_dt) >= 10 else ""
                if _obs_txt:
                    obs_popup_html = (
                        f'<div style="font-size:0.78rem;font-weight:500;color:var(--c-text);margin-top:6px;'
                        f'border-top:1px solid rgba(255,255,255,0.12);padding-top:6px;">'
                        f'&#x1F4AC; {_obs_txt}'
                        + (f' <span style="color:var(--c-text-2);">&middot; {_obs_dt_fmt}</span>' if _obs_dt_fmt else '')
                        + '</div>'
                    )

            prods.append(
                f'<div class="tm-tile{blink_cls}" tabindex="0" title="{r["codigo"]} — {r["produto"]}"'
                f' data-codigo="{cod_str}"'
                f'{ctx_attr}'
                f' style="background:{card_bg};{card_border}'
                f'border-radius:12px;padding:14px;position:relative;{opacity_style}">'
                f'{cat_badge}'
                f'{badge_html}'
                f'<div class="tm-name">{short_name(r["produto"])}</div>'
                f'<div class="tm-info" style="color:{qty_color};">{info}</div>'
                f'{venc_label_html}'
                f'{ciclo_date_html}'
                f'<div class="tm-cod">{r["codigo"]}</div>'
                f'<div class="tm-popup"><div class="tm-popup-code">{r["codigo"]}</div>{r["produto"]}{cooperado_popup_html}{obs_popup_html}</div>'
                f'</div>'
            )

        parts.append(
            f'<div style="width:100%;background:var(--c-surface);border-radius:var(--r-card);padding:12px;'
            f'margin-bottom:10px;">'
            f'<div style="font-size:0.7rem;color:var(--c-label);font-weight:700;text-transform:uppercase;'
            f'letter-spacing:.08em;margin:2px 4px 10px;">'
            f'{cat} <span style="font-size:0.6rem;color:var(--c-faint);font-weight:400;">({len(rows)})</span></div>'
            f'<div class="tm-wrap">{"".join(prods)}</div></div>'
        )

    return f'<div style="display:flex;flex-direction:column;min-height:450px;">{"".join(parts)}</div>'


# ══════════════════════════════════════════════════════════════════════════════
# VENDAS — salvar/carregar dados de vendas para gráficos
# ══════════════════════════════════════════════════════════════════════════════

def save_vendas_historico(records: list, grupo_map: dict, zerados: list = None, is_mestre: bool = False, data_ref: str = None, do_sync: bool = True):
    """Salva dados de vendas no histórico para gráficos.
    - MESTRE: substitui tudo (carga completa)
    - PARCIAL: SUBSTITUI por dia — cada dia gera uma linha separada por produto.
      Se já existe registro para (codigo, data_ref) substitui qtd_vendida pelo valor mais recente.
    - data_ref: data no formato "YYYY-MM-DD". Se None, usa a data atual (horário Brasília).
    """
    try:
        conn = get_db()
        hoje = data_ref if data_ref else datetime.now(tz=_BRT).date().isoformat()  # "YYYY-MM-DD" — chave do dia

        if is_mestre:
            conn.execute("DELETE FROM vendas_historico")
            rows = []
            for r in records:
                rows.append((r["codigo"], r["produto"],
                             r.get("categoria", "OUTROS"),
                             r.get("qtd_vendida", 0),
                             r.get("qtd_sistema", 0), hoje))
            if zerados:
                for z in zerados:
                    if isinstance(z, dict):
                        rows.append((z["codigo"], z["produto"],
                                     z.get("grupo", "OUTROS"),
                                     z.get("qtd_vendida", 0), 0, hoje))
            if rows:
                conn.executemany("""
                    INSERT INTO vendas_historico
                        (codigo, produto, grupo, qtd_vendida, qtd_estoque, data_upload)
                    VALUES (?, ?, ?, ?, ?, ?)
                """, rows)
        else:
            # ── PARCIAL: substitui dia a dia ─────────────────────────────
            # Descobre quais códigos já têm registro HOJE
            todos_records = list(records or []) + [z for z in (zerados or []) if isinstance(z, dict)]
            if not todos_records:
                conn.commit()
                if do_sync:
                    sync_db()
                return

            codigos_hoje_rows = conn.execute(
                "SELECT codigo FROM vendas_historico WHERE data_upload = ?", (hoje,)
            ).fetchall()
            codigos_hoje = {r[0] for r in codigos_hoje_rows}

            updates, inserts = [], []
            for r in todos_records:
                cod  = r["codigo"]
                prod = r.get("produto", cod)
                grp  = r.get("categoria") or r.get("grupo", "OUTROS")
                qtdv = r.get("qtd_vendida", 0)
                qtde = r.get("qtd_sistema", 0)
                if cod in codigos_hoje:
                    updates.append((qtdv, qtde, cod, hoje))
                else:
                    inserts.append((cod, prod, grp, qtdv, qtde, hoje))
                    codigos_hoje.add(cod)   # evita duplicar na mesma chamada

            if updates:
                conn.executemany("""
                    UPDATE vendas_historico
                       SET qtd_vendida = ?,
                           qtd_estoque = ?
                     WHERE codigo = ? AND data_upload = ?
                """, updates)
            if inserts:
                conn.executemany("""
                    INSERT INTO vendas_historico
                        (codigo, produto, grupo, qtd_vendida, qtd_estoque, data_upload)
                    VALUES (?, ?, ?, ?, ?, ?)
                """, inserts)

        conn.commit()
        if do_sync:
            sync_db()
        # Invalida caches que dependem de vendas_historico
        get_vendas_historico.clear()
        get_ultima_venda_por_produto.clear()
        get_vendas_dias_por_produto.clear()
        get_vendas_por_dia.clear()
        get_top_produtos_historico.clear()
        get_periodo_vendas.clear()
        get_datas_vendas_range.clear()
        get_mais_menos_movimentados.clear()
        get_produtos_parados.clear()
        get_esquecidos_com_validade.clear()
        get_giro_ruptura_grupos.clear()
        # CHECK 2 "Possível faturamento" depende de vendas_historico (data_upload
        # mais recente). Sem invalidar estes caches, o alerta usaria o resultado
        # antigo (ttl 1800s) e não dispararia após o upload da planilha de vendas.
        checar_reconciliacao_gv.clear()
        get_resumo_reconciliacao_gv.clear()
        # Saídas sem venda cruzam variacao_estoque × vendas_historico: uma venda
        # recém-carregada pode "explicar" uma queda que estava marcada como
        # possível transferência.
        checar_saidas_sem_venda.clear()
    except Exception:
        pass


# ══════════════════════════════════════════════════════════════════════════════
# FATURAMENTO GV — conferência vendas × faturado por cooperado
# ══════════════════════════════════════════════════════════════════════════════

def save_faturamento_gv(records: list, data_ref: str):
    """
    Salva dados de faturamento GV para o dia de referência.
    Substitui qualquer dado anterior para o mesmo data_ref.
    records: list of dict com chaves: codigo, produto, cooperado, qtd_faturada
    data_ref: str "YYYY-MM-DD"
    """
    try:
        conn = get_db()
        now = datetime.now(tz=_BRT).strftime("%Y-%m-%d %H:%M:%S")
        conn.execute("DELETE FROM faturamento_gv WHERE data_ref = ?", (data_ref,))
        rows = [
            (r["codigo"], r.get("produto", r["codigo"]),
             r.get("cooperado", ""), r.get("qtd_faturada", 0),
             data_ref, now)
            for r in records if r.get("codigo")
        ]
        if rows:
            conn.executemany(
                """INSERT INTO faturamento_gv (codigo, produto, cooperado, qtd_faturada, data_ref, uploaded_em)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                rows,
            )
        conn.commit()
        sync_db()
        get_faturamento_gv.clear()
        get_data_ref_faturamento_gv.clear()
        checar_reconciliacao_gv.clear()
        get_resumo_reconciliacao_gv.clear()
        return True, f"{len(rows)} registros de faturamento GV salvos para {data_ref}."
    except Exception as e:
        return False, f"Erro ao salvar faturamento GV: {_msg_erro_banco(e)}"


@st.cache_data(ttl=1800)
def get_faturamento_gv(data_ref: str = None) -> pd.DataFrame:
    """Retorna dados de faturamento GV. Se data_ref for None, usa o mais recente."""
    cols = ["id", "codigo", "produto", "cooperado", "qtd_faturada", "data_ref", "uploaded_em"]
    try:
        conn = get_db()
        if data_ref is None:
            row = conn.execute("SELECT MAX(data_ref) FROM faturamento_gv").fetchone()
            if not row or not row[0]:
                return pd.DataFrame(columns=cols)
            data_ref = row[0]
        rows = conn.execute(
            "SELECT id, codigo, produto, cooperado, qtd_faturada, data_ref, uploaded_em FROM faturamento_gv WHERE data_ref = ?",
            (data_ref,),
        ).fetchall()
        if rows:
            return pd.DataFrame(rows, columns=cols)
    except Exception as _e_db:
        _avisar_erro_banco('faturamento GV', _e_db)
    return pd.DataFrame(columns=cols)


def parse_faturamento_gv_excel(df: pd.DataFrame):
    """
    Tenta mapear colunas de um DataFrame para o esquema de faturamento GV.
    Retorna (ok: bool, records: list, msg: str).
    Colunas aceitas (case-insensitive, com/sem acento):
        CODIGO/COD, PRODUTO/DESC*, COOPERADO/COOP*/NOME*, QTD*/FATURA*
    """
    import unicodedata as _ud

    def _norm(s):
        return ''.join(
            c for c in _ud.normalize('NFD', str(s).upper())
            if _ud.category(c) != 'Mn'
        ).replace(" ", "_")

    df = df.copy()
    df.columns = [_norm(c) for c in df.columns]

    def _find(keywords):
        for k in keywords:
            for c in df.columns:
                if k in c:
                    return c
        return None

    col_cod  = _find(["CODIGO", "COD"])
    col_prod = _find(["PRODUTO", "DESC", "NOME_PROD", "MERCADORIA"])
    col_coop = _find(["COOPERADO", "COOP", "NOME_COOP", "CLIENTE", "RAZAO", "NOME"])
    col_qtd  = _find(["QTD_FATURA", "FATURA", "QTD_VEND", "QTDE", "QTD", "QUANTIDADE"])

    missing = []
    if not col_cod:
        missing.append("CODIGO")
    if not col_coop:
        missing.append("COOPERADO")
    if not col_qtd:
        missing.append("QTD FATURADA")
    if missing:
        return False, [], (
            f"Colunas obrigatórias não encontradas: {', '.join(missing)}. "
            f"Colunas detectadas: {list(df.columns)}"
        )

    records = []
    for _, row in df.iterrows():
        cod = str(row[col_cod]).strip()
        if not cod or cod.lower() in ("nan", "none", ""):
            continue
        prod = str(row[col_prod]).strip() if col_prod else cod
        coop = str(row[col_coop]).strip() if col_coop else "Sem cooperado"
        if coop.lower() in ("nan", "none", ""):
            coop = "Sem cooperado"
        try:
            qtd = int(float(str(row[col_qtd]).replace(",", ".")))
        except Exception:
            qtd = 0
        records.append({"codigo": cod, "produto": prod, "cooperado": coop, "qtd_faturada": qtd})

    if not records:
        return False, [], "Nenhum registro válido encontrado na planilha."
    return True, records, f"{len(records)} registros encontrados."


# Tolerância padrão para considerar divergência relevante no GV (%)
_GV_THRESHOLD_PCT = 5.0
# Selo 🎯 do CHECK 2: venda do dia até (1 + isto) × falta; acima disso é 📦 (50%)
_QTD_MATCH_TOLERANCIA = 0.50
# Janela máxima (dias) para considerar divergências ativas no CHECK 2
_POSSIVEL_FAT_MAX_DIAS_DIV = 60
# Mínimo de faltas no dia de venda para disparar alerta de possível faturamento
_POSSIVEL_FAT_MIN_ELEGIVEIS = 2
# Valores que aparecem no campo cooperado mas não são nomes reais
_NOMES_INVALIDOS_COOP = {
    "faltando", "falta", "sobra", "sobrando", "ok", "none", "nan",
    "", "sem cooperado", "sem vínculo", "sem vinculo",
}


@st.cache_data(ttl=1800)
def checar_reconciliacao_gv() -> list:
    """
    Dois checks independentes retornam alertas por cooperado:

    CHECK 1 — GV × Vendas (requer faturamento_gv carregado):
      Para cada cooperado no faturamento_gv, soma as vendas do dia.
      Alerta quando divergência > _GV_THRESHOLD_PCT.

    CHECK 2 — "Possível faturamento" (automático, sem GV):
      O cooperado paga tudo de uma vez: dispara quando existe UM dia de venda
      em que TODAS as faltas abertas dele lançadas até aquele dia foram
      vendidas (venda do dia >= falta). Selo: 🎯 até 150% da falta, 📦 acima.
      Ver _diagnostico_possivel_faturamento.
      Nomes de status ("Faltando", "Sobrando", etc.) são ignorados.
    """
    try:
        conn = get_db()
        alertas: dict = {}   # chave: cooperado → dict de alerta

        # ── CHECK 1: faturamento_gv × vendas_historico ────────────────────
        row = conn.execute("SELECT MAX(data_ref) FROM faturamento_gv").fetchone()
        data_ref_gv = row[0] if row and row[0] else None

        if data_ref_gv:
            fat_rows = conn.execute(
                "SELECT cooperado, codigo, qtd_faturada FROM faturamento_gv WHERE data_ref = ?",
                (data_ref_gv,),
            ).fetchall()

            if fat_rows:
                vend_rows = conn.execute(
                    """SELECT v.codigo, v.qtd_vendida, COALESCE(em.nota, '') AS cooperado
                       FROM vendas_historico v
                       LEFT JOIN estoque_mestre em ON em.codigo = v.codigo
                       WHERE v.data_upload = ?""",
                    (data_ref_gv,),
                ).fetchall()

                fat_by_coop: dict = {}
                for coop, cod, qtd in fat_rows:
                    fat_by_coop.setdefault(coop.strip(), {})[_codigo_key(cod)] = qtd

                vend_by_nota: dict = {}
                for cod, qtd, c_nota in vend_rows:
                    vend_by_nota.setdefault(c_nota.strip(), {})[_codigo_key(cod)] = int(qtd)

                for coop, fat_dict in fat_by_coop.items():
                    qtd_fat = sum(fat_dict.values())
                    if qtd_fat == 0:
                        continue
                    coop_vend = vend_by_nota.get(coop, {})
                    qtd_vend = sum(coop_vend.get(cod, 0) for cod in fat_dict)
                    delta_abs = abs(qtd_vend - qtd_fat)
                    delta_pct = (delta_abs / qtd_fat) * 100
                    if delta_pct > _GV_THRESHOLD_PCT:
                        alertas[coop] = {
                            "cooperado": coop,
                            "qtd_vendida": qtd_vend,
                            "qtd_faturada": qtd_fat,
                            "delta_abs": delta_abs,
                            "delta_pct": round(delta_pct, 1),
                            "data_ref": data_ref_gv,
                            "status": "falta" if qtd_vend < qtd_fat else "sobra",
                            "origem": "gv",
                        }

        # ── CHECK 2: um dia de venda em que todas as faltas casam ─────────
        _diag = _diagnostico_possivel_faturamento(conn)
        data_ref_vend = _diag["data_ref_vend"]
        for _c in _diag["cooperados"]:
            if not _c["qualifica"]:
                continue
            coop = _c["cooperado"]
            matches_qtd = [
                {
                    "produto": d["produto"],
                    "codigo": d["codigo"],
                    "delta": -d["falta_no_dia"],
                    "qtd_vendida": d["vendido_no_dia"],
                    "dia_venda": _c["dia"],
                    "nivel": d["nivel"],
                }
                for d in _c["detalhes"] if d["nivel"]
            ]
            _extra = {
                "itens_possiveis": matches_qtd,
                "itens_bate": [m for m in matches_qtd if m["nivel"] == "bate"],
                "itens_cobre": [m for m in matches_qtd if m["nivel"] == "cobre"],
                "nivel": _c["nivel"],
                "dia_venda": _c["dia"],
            }
            # Enriquece alerta GV existente ou cria novo
            if coop in alertas:
                alertas[coop]["origem"] = "gv+divergencias"
                alertas[coop].update(_extra)
            else:
                alertas[coop] = {
                    "cooperado": coop,
                    "qtd_vendida": sum(m["qtd_vendida"] for m in matches_qtd),
                    "qtd_faturada": 0,
                    "delta_abs": sum(abs(m["delta"]) for m in matches_qtd),
                    "delta_pct": 0.0,
                    "data_ref": data_ref_vend,
                    "status": "possivel_faturamento",
                    "origem": "divergencias",
                    "n_total_div": _c["n_itens"],
                    **_extra,
                }

        return list(alertas.values())
    except Exception as _e_db:
        _avisar_erro_banco('reconciliação GV', _e_db)
        return []


def _chave_nome_produto(texto) -> str:
    """Maiúsculo, sem acento, espaços colapsados (chaveNomeProduto do Gondolas)."""
    t = unicodedata.normalize("NFD", str(texto or "").strip().upper())
    t = "".join(ch for ch in t if not unicodedata.combining(ch))
    return " ".join(t.split())


def _gemeo_us(ck: str) -> str:
    """O gêmeo com/sem "US" do código já normalizado (227579 ↔ US227579), ou ""."""
    if ck.startswith("US") and ck[2:].isdigit():
        return ck[2:]
    if ck.isdigit():
        return "US" + ck
    return ""


def _nomes_fora_do_mestre(conn, ja_tem: set) -> list:
    """[(codigo, produto)] dos códigos que não estão em `ja_tem`, com o nome da
    planilha de vendas, da contagem ou da divergência (nessa ordem). Produto
    que zerou sai do estoque_mestre; sem isso o 227579 e o US227579 (Alion 5L)
    ficavam cada um num grupo."""
    out, visto = [], set(ja_tem)
    for tabela in ("vendas_historico", "contagem_itens", "divergencias"):
        try:
            rows = conn.execute(
                f"SELECT UPPER(TRIM(codigo)), MAX(produto) FROM {tabela} "
                "GROUP BY UPPER(TRIM(codigo))"
            ).fetchall()
        except Exception:
            continue  # tabela ausente neste banco
        for cod, prod in rows:
            ck = _codigo_key(cod)
            if ck and ck not in visto:
                visto.add(ck)
                out.append((ck, prod))
    return out


def _grupos_codigos_irmaos(conn, nomes) -> dict:
    """codigo → id do grupo de códigos do mesmo produto. Mesma regra do
    camda-mcp (gondolas.ts/montarVinculos) — mude os dois juntos:
    1. vínculo do mapa (mapa_produtos.codigo + mapa_produtos_codigos);
    2. sem vínculo, a mesma chave de nome. `nomes` = [(codigo, produto)], o
       primeiro nome de cada código vale; código que não veio em `nomes` usa o
       nome das vendas/contagem/divergências (_nomes_fora_do_mestre);
    3. o mesmo número com e sem "US" é o mesmo produto: o sem vínculo entra no
       produto do mapa do gêmeo, e dois sem vínculo juntam os grupos de nome.
       Só não junta quando os dois estão vinculados a produtos diferentes.
    Código fora de tudo fica sozinho (grupo = ele mesmo)."""
    pid_por_cod: dict = {}
    for sql in ("SELECT codigo, produto_id FROM mapa_produtos WHERE codigo IS NOT NULL",
                "SELECT codigo, produto_id FROM mapa_produtos_codigos"):
        try:
            rows = conn.execute(sql).fetchall()
        except Exception:
            continue  # tabela/coluna do mapa ausente neste banco
        for cod, pid in rows:
            ck, pid = _codigo_key(cod), str(pid or "").strip()
            if ck and pid:
                pid_por_cod[ck] = pid
    chave_de: dict = {}
    conhecidos = set(pid_por_cod)
    nomes = list(nomes)
    nomes += _nomes_fora_do_mestre(conn, {_codigo_key(c) for c, _ in nomes} | conhecidos)
    for cod, prod in nomes:
        ck = _codigo_key(cod)
        if not ck or ck in conhecidos:
            continue
        conhecidos.add(ck)
        chave = _chave_nome_produto(prod)
        if chave:
            chave_de[ck] = chave
    # regra 3, gêmeo com vínculo
    for ck in list(conhecidos):
        if ck not in pid_por_cod and pid_por_cod.get(_gemeo_us(ck)):
            pid_por_cod[ck] = pid_por_cod[_gemeo_us(ck)]
    # regra 2 + 3 entre os sem vínculo: união das chaves de nome
    pai: dict = {}

    def _raiz(k):
        r = k
        while pai.get(r, r) != r:
            r = pai[r]
        pai[k] = r
        return r

    sem_vinculo = [ck for ck in conhecidos if ck not in pid_por_cod]
    for ck in sem_vinculo:
        g = _gemeo_us(ck)
        if not g or g not in conhecidos or g in pid_por_cod:
            continue
        k = chave_de.get(ck) or chave_de.get(g) or f"#US{ck[2:] if ck.startswith('US') else ck}"
        chave_de.setdefault(ck, k)
        chave_de.setdefault(g, k)
        ra, rb = _raiz(chave_de[ck]), _raiz(chave_de[g])
        if ra != rb:
            pai[max(ra, rb)] = min(ra, rb)
    grupo: dict = {ck: f"pid:{pid}" for ck, pid in pid_por_cod.items()}
    for ck in sem_vinculo:
        grupo[ck] = f"nome:{_raiz(chave_de[ck])}" if ck in chave_de else f"cod:{ck}"
    return grupo


def _nivel_venda_no_dia(falta: int, vendido: int):
    """Uma falta (positiva) contra a venda de UM dia. Só casa com venda >= falta
    (o cooperado paga tudo de uma vez: vender menos não fecha a falta). Selo só
    informativo: "bate" até (1 + _QTD_MATCH_TOLERANCIA) × falta, "cobre" acima.
    None = não casa."""
    if vendido < falta or vendido <= 0:
        return None
    if vendido - falta <= _QTD_MATCH_TOLERANCIA * falta:
        return "bate"
    return "cobre"


def _diagnostico_possivel_faturamento(conn, hoje: date = None) -> dict:
    """Núcleo do CHECK 2 ("Possível faturamento"), usado pelo alerta
    (checar_reconciliacao_gv) e pelo diagnóstico da aba de Conferência.

    O cooperado paga tudo de uma vez. Para cada dia D com vendas, a partir da
    divergência mais antiga do cooperado (janela de _POSSIVEL_FAT_MAX_DIAS_DIV
    dias), entram TODAS as faltas dele lançadas até D (o próprio dia conta),
    somadas por produto — códigos irmãos são o mesmo produto
    (_grupos_codigos_irmaos). Cada falta casa só se a venda daquele dia sozinho
    for >= falta; venda menor ou sem venda no dia = não casa. Selo informativo:
    "bate" até (1 + _QTD_MATCH_TOLERANCIA) × falta, "cobre" acima. Sobra nunca entra.
    O dia qualifica com >= _POSSIVEL_FAT_MIN_ELEGIVEIS faltas e TODAS casando.
    Vale o dia com mais faltas casando; no empate, o mais antigo. Sem dia que
    qualifique, o diagnóstico mostra o melhor dia e quais faltas impediram.
    Nível do cooperado: "bate_certinho" se todas têm selo 🎯, senão "vendas_cobrem".
    """
    out = {"data_ref_vend": None, "n_vend": 0, "n_div_window": 0, "cooperados": []}
    vend_ref_row = conn.execute("SELECT MAX(data_upload) FROM vendas_historico").fetchone()
    data_ref_vend = vend_ref_row[0] if vend_ref_row and vend_ref_row[0] else None
    out["data_ref_vend"] = data_ref_vend
    if not data_ref_vend:
        return out

    hoje = hoje or datetime.now(tz=_BRT).date()
    cutoff = (hoje - timedelta(days=_POSSIVEL_FAT_MAX_DIAS_DIV)).isoformat()

    vend_rows = conn.execute(
        "SELECT codigo, produto, qtd_vendida, data_upload FROM vendas_historico WHERE data_upload >= ?",
        (cutoff,),
    ).fetchall()
    div_rows = conn.execute(
        "SELECT cooperado, codigo, produto, delta, status, criado_em FROM divergencias"
        " WHERE cooperado != '' AND criado_em >= ? ORDER BY id",
        (cutoff,),
    ).fetchall()
    out["n_div_window"] = len(div_rows)

    # Nomes para os irmãos: estoque_mestre primeiro; código que só aparece na
    # divergência ou na venda (ex.: Phosfix 222534) usa o nome gravado ali.
    nomes = list(conn.execute("SELECT codigo, produto FROM estoque_mestre").fetchall())
    nomes += [(r[1], r[2]) for r in div_rows] + [(r[0], r[1]) for r in vend_rows]
    grupo_de = _grupos_codigos_irmaos(conn, nomes)
    _g = lambda ck: grupo_de.get(ck) or f"cod:{ck}"

    # grupo → {dia: qtd}; dias com venda
    vendas_por_grupo: dict = {}
    dias_venda = set()
    n_vend_ultimo = set()
    for cod, _prod, qtd, dia in vend_rows:
        ck = _codigo_key(cod)
        if not ck:
            continue
        dia = str(dia or "")[:10]
        por_dia = vendas_por_grupo.setdefault(_g(ck), {})
        por_dia[dia] = por_dia.get(dia, 0) + int(qtd or 0)
        if int(qtd or 0) > 0:
            dias_venda.add(dia)
        if dia == str(data_ref_vend)[:10]:
            n_vend_ultimo.add(ck)
    out["n_vend"] = len(n_vend_ultimo)
    dias_venda = sorted(dias_venda)

    # Agrupa o cooperado sem diferenciar maiúsculas/minúsculas nem espaços
    # extras ("Serginho" e "SERGINHO " são o mesmo) — só na comparação, o
    # gravado não muda. Mostra a grafia que mais aparece (empate: a primeira).
    por_coop: dict = {}
    grafias: dict = {}
    for coop, cod, prod, delta, _st, criado in div_rows:
        coop = " ".join((coop or "").split())
        # Filtra nomes inválidos (status, keywords, etc.)
        if not coop or coop.lower() in _NOMES_INVALIDOS_COOP:
            continue
        ck = _codigo_key(cod)
        if not ck:
            continue
        chave = coop.lower()
        cont = grafias.setdefault(chave, {})
        cont[coop] = cont.get(coop, 0) + 1
        por_coop.setdefault(chave, []).append({
            "grupo": _g(ck), "codigo": ck, "produto": prod,
            "delta": int(delta or 0), "dia": str(criado or "")[:10],
        })

    for chave, items in por_coop.items():
        coop = max(grafias[chave].items(), key=lambda kv: kv[1])[0]
        # por produto: códigos (na ordem em que aparecem), nome, dia da 1ª divergência
        info: dict = {}
        for it in items:
            g = info.setdefault(it["grupo"], {"codigos": [], "produto": it["produto"], "desde": it["dia"]})
            if it["codigo"] not in g["codigos"]:
                g["codigos"].append(it["codigo"])
            g["desde"] = min(g["desde"], it["dia"])
        inicio = min(it["dia"] for it in items)

        def _avaliar(dia):
            """Faltas lançadas até `dia` (somadas por produto) × venda do dia."""
            delta_ate: dict = {}
            for it in items:
                if it["dia"] <= dia:
                    delta_ate[it["grupo"]] = delta_ate.get(it["grupo"], 0) + it["delta"]
            linhas = []
            for g, d in delta_ate.items():
                if d >= 0:
                    continue  # sobra (ou zerada) não entra
                v = vendas_por_grupo.get(g, {}).get(dia, 0)
                linhas.append((g, -d, v, _nivel_venda_no_dia(-d, v)))
            return linhas

        melhor = None   # (dia, linhas) que qualifica
        perto = None    # melhor dia que não qualifica
        for dia in dias_venda:
            if dia < inicio or dia > hoje.isoformat():
                continue
            linhas = _avaliar(dia)
            n_ok = sum(1 for l in linhas if l[3])
            if len(linhas) >= _POSSIVEL_FAT_MIN_ELEGIVEIS and n_ok == len(linhas):
                if melhor is None or n_ok > len(melhor[1]):
                    melhor = (dia, linhas)
            elif linhas:
                n_falha = len(linhas) - n_ok
                if (perto is None or n_ok > perto[2]
                        or (n_ok == perto[2] and n_falha < len(perto[1]) - perto[2])):
                    perto = (dia, linhas, n_ok)

        if melhor:
            dia, linhas = melhor
            ok = True
            motivo = f"✅ tudo vendido em {_fmt_dia_iso_br(dia)}"
        elif perto:
            dia, linhas, n_ok = perto
            ok = False
            if len(linhas) < _POSSIVEL_FAT_MIN_ELEGIVEIS:
                motivo = (f"nenhum dia com {_POSSIVEL_FAT_MIN_ELEGIVEIS}+ faltas; "
                          f"melhor dia {_fmt_dia_iso_br(dia)}: {len(linhas)} falta")
            else:
                _imp = ", ".join(info[l[0]]["produto"][:30].rstrip() for l in linhas if not l[3])
                motivo = (f"melhor dia {_fmt_dia_iso_br(dia)}: {n_ok} de {len(linhas)} casaram — "
                          f"impediram: {_imp}")
        else:
            dia, linhas, ok = None, [], False
            motivo = "sem venda de nenhum produto desde a divergência"

        no_dia = {l[0]: l for l in linhas}
        detalhes = []
        for g, gi in info.items():
            vendas_g = vendas_por_grupo.get(g, {})
            qv_periodo = sum(q for d_, q in vendas_g.items() if d_ >= gi["desde"])
            delta_tot = sum(it["delta"] for it in items if it["grupo"] == g)
            l = no_dia.get(g)
            detalhes.append({
                "produto": gi["produto"], "codigo": "/".join(gi["codigos"]),
                "delta": delta_tot,
                # falta somada até o dia (None = lançada depois do dia ou sobra)
                "falta_no_dia": l[1] if l else None,
                "vendido_no_dia": l[2] if l else None,
                "nivel": l[3] if l else None,
                "entrou_no_dia": l is not None,
                "impediu": bool(l) and l[3] is None,
                # informativo: vendas desde a 1ª divergência do produto
                "vendas_desde": gi["desde"],
                "qtd_vend": qv_periodo if qv_periodo > 0 else None,
            })

        n_bate = sum(1 for l in linhas if l[3] == "bate")
        n_cobre = sum(1 for l in linhas if l[3] == "cobre")
        out["cooperados"].append({
            "cooperado": coop, "n_itens": len(items),
            "dia": dia, "n_faltas_dia": len(linhas),
            "n_matches": n_bate + n_cobre, "n_bate": n_bate, "n_cobre": n_cobre,
            "nivel": ("bate_certinho" if n_cobre == 0 else "vendas_cobrem") if ok else None,
            "qualifica": ok, "motivo": motivo, "detalhes": detalhes,
        })
    return out


def _fmt_dia_iso_br(iso) -> str:
    try:
        return date.fromisoformat(str(iso)[:10]).strftime("%d/%m")
    except ValueError:
        return str(iso or "—")


def diagnosticar_possivel_faturamento() -> dict:
    """Mesmo cálculo do CHECK 2 de checar_reconciliacao_gv, mas registra POR QUE
    cada cooperado qualifica ou não. Usado no painel de Conferência para depurar
    o alerta 'Possível faturamento'.
    """
    try:
        out = _diagnostico_possivel_faturamento(get_db())
        out["erro"] = None
        return out
    except Exception as e:
        return {"data_ref_vend": None, "n_vend": 0, "n_div_window": 0,
                "cooperados": [], "erro": str(e)}


@st.cache_data(ttl=1800)
def get_resumo_reconciliacao_gv() -> pd.DataFrame:
    """
    Retorna DataFrame completo da reconciliação GV vs Vendas
    para exibição na UI (todos os cooperados, não só os divergentes).
    """
    try:
        conn = get_db()
        row = conn.execute("SELECT MAX(data_ref) FROM faturamento_gv").fetchone()
        if not row or not row[0]:
            return pd.DataFrame()
        data_ref = row[0]

        fat_rows = conn.execute(
            "SELECT cooperado, SUM(qtd_faturada) FROM faturamento_gv WHERE data_ref = ? GROUP BY cooperado",
            (data_ref,),
        ).fetchall()
        vend_rows = conn.execute(
            """SELECT COALESCE(em.nota, 'Sem vínculo') AS cooperado, SUM(v.qtd_vendida)
               FROM vendas_historico v
               LEFT JOIN estoque_mestre em ON em.codigo = v.codigo
               WHERE v.data_upload = ?
               GROUP BY COALESCE(em.nota, 'Sem vínculo')""",
            (data_ref,),
        ).fetchall()

        fat_map = {r[0].strip(): int(r[1] or 0) for r in fat_rows}
        vend_map = {r[0].strip(): int(r[1] or 0) for r in vend_rows}

        coops = sorted(set(list(fat_map.keys()) + list(vend_map.keys())))
        records = []
        for coop in coops:
            qtd_fat = fat_map.get(coop, 0)
            qtd_vend = vend_map.get(coop, 0)
            delta = qtd_vend - qtd_fat
            pct = round((abs(delta) / qtd_fat * 100) if qtd_fat > 0 else 0.0, 1)
            status = "✅ OK" if pct <= _GV_THRESHOLD_PCT else ("🔴 Falta" if delta < 0 else "🟡 Sobra")
            records.append({
                "Cooperado": coop,
                "Qtd Faturada (GV)": qtd_fat,
                "Qtd Vendida (Sistema)": qtd_vend,
                "Diferença": delta,
                "Divergência %": pct,
                "Status": status,
            })
        return pd.DataFrame(records)
    except Exception as _e_db:
        _avisar_erro_banco('reconciliação GV', _e_db)
        return pd.DataFrame()


@st.cache_data(ttl=1800)
def get_data_ref_faturamento_gv() -> str:
    """Retorna o data_ref mais recente do faturamento GV, ou '' se não houver."""
    try:
        row = get_db().execute("SELECT MAX(data_ref) FROM faturamento_gv").fetchone()
        return row[0] if row and row[0] else ""
    except Exception:
        return ""


# Janela máxima de vendas_historico para análises de agregação (dias).
# Funções que precisam do histórico completo usam a tabela diretamente sem este filtro.
_JANELA_VENDAS_DIAS = 180


@st.cache_data(ttl=1800)
def get_vendas_historico() -> pd.DataFrame:
    """Retorna vendas ACUMULADAS por produto (soma dos últimos _JANELA_VENDAS_DIAS dias)."""
    try:
        rows = get_db().execute(f"""
            WITH last_upload AS (
                SELECT codigo, MAX(data_upload) AS max_date
                  FROM vendas_historico
                 WHERE data_upload >= date('now', '-{_JANELA_VENDAS_DIAS} days')
                 GROUP BY codigo
            ),
            last_estoque AS (
                SELECT v.codigo, v.qtd_estoque
                  FROM vendas_historico v
                  JOIN last_upload lu ON lu.codigo = v.codigo
                                    AND lu.max_date = v.data_upload
                 GROUP BY v.codigo
            )
            SELECT v.codigo, v.produto, v.grupo,
                   SUM(v.qtd_vendida)                       AS qtd_vendida,
                   COALESCE(em.qtd_sistema, le.qtd_estoque) AS qtd_estoque,
                   MAX(v.data_upload)                       AS data_upload
              FROM vendas_historico v
              LEFT JOIN estoque_mestre em ON em.codigo = v.codigo
              LEFT JOIN last_estoque le   ON le.codigo = v.codigo
             WHERE v.data_upload >= date('now', '-{_JANELA_VENDAS_DIAS} days')
             GROUP BY v.codigo
             ORDER BY SUM(v.qtd_vendida) DESC
        """).fetchall()
        if rows:
            return pd.DataFrame(rows, columns=["codigo", "produto", "grupo", "qtd_vendida", "qtd_estoque", "data_upload"])
    except Exception as _e_db:
        _avisar_erro_banco('histórico de vendas', _e_db)
    return pd.DataFrame()


@st.cache_data(ttl=1800)
def get_ultima_venda_por_produto() -> pd.DataFrame:
    """Retorna, para cada produto, a data da última venda registrada e a quantidade vendida naquele dia."""
    try:
        rows = get_db().execute("""
            WITH max_dates AS (
                SELECT codigo, MAX(data_upload) AS ultima_data
                  FROM vendas_historico
                 GROUP BY codigo
            ),
            last_day AS (
                SELECT v.codigo, v.produto, v.grupo,
                       v.data_upload          AS ultima_data,
                       SUM(v.qtd_vendida)     AS qtd_ultimo_dia
                  FROM vendas_historico v
                  JOIN max_dates md ON md.codigo = v.codigo
                                  AND md.ultima_data = v.data_upload
                 GROUP BY v.codigo
            ),
            totals AS (
                SELECT codigo, SUM(qtd_vendida) AS qtd_total
                  FROM vendas_historico
                 GROUP BY codigo
            )
            SELECT ld.codigo, ld.produto, ld.grupo,
                   ld.ultima_data, ld.qtd_ultimo_dia, t.qtd_total
              FROM last_day ld
              JOIN totals t ON t.codigo = ld.codigo
             ORDER BY ld.ultima_data DESC, ld.produto ASC
        """).fetchall()
        if rows:
            return pd.DataFrame(rows, columns=["codigo", "produto", "grupo", "ultima_data", "qtd_ultimo_dia", "qtd_total"])
    except Exception as _e_db:
        _avisar_erro_banco('última venda por produto', _e_db)
    return pd.DataFrame()


@st.cache_data(ttl=1800)
def get_vendas_dias_por_produto(codigo: str) -> pd.DataFrame:
    """Todos os dias em que UM produto foi vendido, do mais recente ao mais antigo.

    Complementa get_ultima_venda_por_produto(), que agrupa por código e por
    isso devolve só a última data de cada produto. Aqui não há GROUP BY codigo
    nem janela de dias: é o histórico inteiro daquele código, um registro por
    dia. Quantidade crua, sem a conversão de m² das LONAS, para bater com a
    coluna "Qtd no Dia" da tabela da aba.
    """
    if not codigo:
        return pd.DataFrame()
    try:
        rows = get_db().execute("""
            SELECT date(v.data_upload) AS dia,
                   SUM(v.qtd_vendida)  AS qtd
              FROM vendas_historico v
             WHERE v.codigo = ?
             GROUP BY date(v.data_upload)
             ORDER BY dia DESC
        """, (str(codigo),)).fetchall()
        if rows:
            return pd.DataFrame(rows, columns=["dia", "qtd"])
    except Exception as _e_db:
        _avisar_erro_banco('dias de venda por produto', _e_db)
    return pd.DataFrame()


@st.cache_data(ttl=1800)
def get_periodo_vendas() -> int:
    """Retorna o número de dias distintos com vendas registradas."""
    try:
        row = get_db().execute(
            "SELECT COUNT(DISTINCT data_upload) FROM vendas_historico"
        ).fetchone()
        if row and row[0]:
            return max(int(row[0]), 1)
    except Exception:
        pass
    return 1


@st.cache_data(ttl=1800)
def get_vendas_por_dia() -> pd.DataFrame:
    """Retorna total de unidades vendidas por dia (para o gráfico de histórico).

    Lonas/filmes com dimensões no nome são convertidos de m² para unidades
    antes de somar por dia.
    """
    try:
        rows = get_db().execute(f"""
            SELECT DATE(data_upload) AS dia,
                   codigo,
                   produto,
                   grupo,
                   SUM(qtd_vendida) AS qtd_vendida
              FROM vendas_historico
             WHERE data_upload >= date('now', '-{_JANELA_VENDAS_DIAS} days')
             GROUP BY DATE(data_upload), codigo
             ORDER BY DATE(data_upload) ASC
        """).fetchall()
        if rows:
            df = pd.DataFrame(rows, columns=["dia", "codigo", "produto", "grupo", "qtd_vendida"])

            def _conv(r):
                if r["grupo"] == "LONAS":
                    m = _RE_LONA_DIM.search(str(r["produto"]))
                    if m:
                        area = (float(m.group(1).replace(",", "."))
                                * float(m.group(2).replace(",", ".")))
                        if area > 0:
                            return max(1, round(r["qtd_vendida"] / area))
                return r["qtd_vendida"]

            df["qtd_vendida"] = df.apply(_conv, axis=1)
            df_dia = df.groupby("dia", as_index=False).agg(
                total_vendido=("qtd_vendida", "sum"),
                produtos_vendidos=("codigo", "nunique"),
            )
            df_dia["dia"] = pd.to_datetime(df_dia["dia"]).dt.date
            return df_dia
    except Exception as _e_db:
        _avisar_erro_banco('vendas por dia', _e_db)
    return pd.DataFrame()


_RE_LONA_DIM = re.compile(r'(\d+(?:[.,]\d+)?)\s*[xX]\s*(\d+(?:[.,]\d+)?)')


@st.cache_data(ttl=1800)
def get_top_produtos_historico(top_n: int = 15) -> pd.DataFrame:
    """Retorna os top N produtos mais vendidos no período acumulado.

    Para lonas/filmes agrícolas cujo nome contém dimensões (ex: 10x50),
    o total em m² é convertido para unidades (rolos) dividindo pela área.
    Lonas sem dimensões no nome permanecem com contagem por unidade.
    """
    try:
        rows = get_db().execute("""
            SELECT produto, grupo, SUM(qtd_vendida) AS total
              FROM vendas_historico
             GROUP BY produto
             ORDER BY total DESC
        """).fetchall()
        if rows:
            df = pd.DataFrame(rows, columns=["produto", "grupo", "total"])

            def _ajustar_lona(r):
                if r["grupo"] == "LONAS":
                    m = _RE_LONA_DIM.search(r["produto"])
                    if m:
                        area = (float(m.group(1).replace(",", "."))
                                * float(m.group(2).replace(",", ".")))
                        if area > 0:
                            return max(1, round(r["total"] / area))
                return r["total"]

            df["total"] = df.apply(_ajustar_lona, axis=1)
            return (
                df.nlargest(top_n, "total")
                .sort_values("total", ascending=False)
                .reset_index(drop=True)
            )
    except Exception as _e_db:
        _avisar_erro_banco('mais vendidos', _e_db)
    return pd.DataFrame()


# ══════════════════════════════════════════════════════════════════════════════
# INFOGRÁFICOS — funções de dados
# ══════════════════════════════════════════════════════════════════════════════

@st.cache_data(ttl=1800)
def get_datas_vendas_range() -> tuple:
    """Retorna (data_min, data_max) das vendas registradas."""
    try:
        row = get_db().execute(
            "SELECT MIN(data_upload), MAX(data_upload) FROM vendas_historico"
        ).fetchone()
        if row and row[0] and row[1]:
            return date.fromisoformat(row[0]), date.fromisoformat(row[1])
    except Exception:
        pass
    hoje = datetime.now(tz=_BRT).date()
    return hoje - timedelta(days=30), hoje


@st.cache_data(ttl=600)
def get_grupos_vendas() -> list:
    """Retorna lista de grupos únicos na tabela de vendas."""
    try:
        rows = get_db().execute(
            "SELECT DISTINCT grupo FROM vendas_historico ORDER BY grupo"
        ).fetchall()
        return [r[0] for r in rows if r[0]]
    except Exception as _e_db:
        _avisar_erro_banco('grupos de vendas', _e_db)
        return []


@st.cache_data(ttl=1800)
def get_vendas_heatmap(data_inicio: str, data_fim: str) -> pd.DataFrame:
    """Retorna vendas por produto e dia da semana para o heatmap."""
    try:
        rows = get_db().execute("""
            SELECT codigo, produto, grupo, SUM(qtd_vendida) AS qtd_vendida, data_upload
            FROM vendas_historico
            WHERE data_upload >= ? AND data_upload <= ?
            GROUP BY codigo, data_upload
        """, (data_inicio, data_fim)).fetchall()
        if rows:
            df = pd.DataFrame(rows, columns=["codigo", "produto", "grupo", "qtd_vendida", "data_upload"])
            df["data_upload"] = pd.to_datetime(df["data_upload"])
            df["dia_semana"] = df["data_upload"].dt.dayofweek  # 0=Seg, 6=Dom
            # Normaliza filmes agrícolas de m² para unidades (rolos)
            areas = df["produto"].apply(_area_filme)
            df["qtd_vendida"] = (df["qtd_vendida"] / areas).round().astype(int)
            top20_codigos = df.groupby("codigo")["qtd_vendida"].sum().nlargest(20).index
            df = df[df["codigo"].isin(top20_codigos)]
            return df.groupby(["produto", "dia_semana"], as_index=False)["qtd_vendida"].sum()
    except Exception as _e_db:
        _avisar_erro_banco('mapa de calor de vendas', _e_db)
    return pd.DataFrame()


@st.cache_data(ttl=1800)
def get_mais_menos_movimentados(data_inicio: str, data_fim: str, grupo: str = "Todos") -> pd.DataFrame:
    """Retorna produtos ordenados por volume de vendas no período (excluindo zerados)."""
    try:
        if grupo != "Todos":
            rows = get_db().execute("""
                SELECT codigo, produto, grupo, SUM(qtd_vendida) AS total_vendido
                FROM vendas_historico
                WHERE data_upload >= ? AND data_upload <= ?
                  AND grupo = ?
                GROUP BY codigo
                HAVING total_vendido > 0
                ORDER BY total_vendido DESC
            """, (data_inicio, data_fim, grupo)).fetchall()
        else:
            rows = get_db().execute("""
                SELECT codigo, produto, grupo, SUM(qtd_vendida) AS total_vendido
                FROM vendas_historico
                WHERE data_upload >= ? AND data_upload <= ?
                GROUP BY codigo
                HAVING total_vendido > 0
                ORDER BY total_vendido DESC
            """, (data_inicio, data_fim)).fetchall()
        if rows:
            df = pd.DataFrame(rows, columns=["codigo", "produto", "grupo", "total_vendido"])
            df = _normalizar_qtd_filme(df)
            df = df[df["total_vendido"] > 0].sort_values("total_vendido", ascending=False)
            return df.reset_index(drop=True)
    except Exception as _e_db:
        _avisar_erro_banco('mais e menos movimentados', _e_db)
    return pd.DataFrame()


@st.cache_data(ttl=1800)
def get_produtos_sem_principio_ativo() -> list:
    """Retorna defensivos do estoque que não têm princípio ativo resolvível,
    usando o mesmo matching multi-etapa da aba P. Ativos (nome só parecido com
    outro produto não conta: ele entra nesta lista)."""
    try:
        conn = get_db()
        rows = conn.execute("""
            SELECT produto, categoria, criado_em
            FROM estoque_mestre
            WHERE categoria IN ('HERBICIDAS','FUNGICIDAS','INSETICIDAS','NEMATICIDAS')
              AND qtd_sistema != 0
            ORDER BY criado_em DESC
        """).fetchall()
        if not rows:
            return []

        # Monta o mesmo mapa combinado que a aba P. Ativos usa
        pa_rows = conn.execute(
            "SELECT produto, principio_ativo FROM principios_ativos"
        ).fetchall()
        mapa_db = {str(r[0]).strip().upper(): str(r[1]).strip() for r in pa_rows}
        mapa_excel = carregar_mapa_produtos_camda()
        mapa_combinado = {**mapa_excel, **mapa_db}

        if not mapa_combinado:
            return list(rows)

        _idx = _build_pa_lookup(mapa_combinado)

        sem_pa = []
        for produto, categoria, criado_em in rows:
            pa = _lookup_pa_from_index(str(produto), *_idx)
            if not pa:
                sem_pa.append((produto, categoria, criado_em))

        return sem_pa
    except Exception as _e_db:
        _avisar_erro_banco('produtos sem princípio ativo', _e_db)
        return []


@st.cache_data(ttl=1800)
def get_produtos_parados(dias_min: int) -> pd.DataFrame:
    """Retorna produtos sem movimentação de vendas há mais de X dias."""
    try:
        hoje = datetime.now(tz=_BRT).date()
        rows = get_db().execute(f"""
            SELECT
                e.codigo,
                e.produto,
                e.categoria AS grupo,
                e.qtd_sistema AS qtd_estoque,
                COALESCE(MAX(v.data_upload), '') AS ultima_venda
            FROM estoque_mestre e
            LEFT JOIN vendas_historico v ON v.codigo = e.codigo
              AND v.data_upload >= date('now', '-{_JANELA_VENDAS_DIAS} days')
            WHERE e.qtd_sistema > 0
            GROUP BY e.codigo
        """).fetchall()
        if not rows:
            return pd.DataFrame()
        df = pd.DataFrame(rows, columns=["codigo", "produto", "grupo", "qtd_estoque", "ultima_venda"])

        # Valor imobilizado via validade_lotes (best-effort join)
        try:
            vl_rows = get_db().execute(
                "SELECT produto, SUM(valor) FROM validade_lotes GROUP BY produto"
            ).fetchall()
            vl_map = {r[0].strip().upper(): float(r[1] or 0) for r in vl_rows if r[0]}
        except Exception as _e_db:
            _avisar_erro_banco('produtos parados', _e_db)
            vl_map = {}

        df["valor_imobilizado"] = df["produto"].apply(lambda p: vl_map.get(str(p).strip().upper(), 0.0))

        def _dias(ultima: str) -> int:
            if not ultima:
                return 9999
            try:
                return (hoje - date.fromisoformat(ultima)).days
            except Exception:
                return 9999

        df["dias_parado"] = df["ultima_venda"].apply(_dias)
        df = df[df["dias_parado"] >= dias_min].copy()

        def _fmt_data(s: str) -> str:
            if not s:
                return "Nunca"
            try:
                return datetime.strptime(s, "%Y-%m-%d").strftime("%d/%m/%Y")
            except Exception:
                return s

        df["ultima_venda_fmt"] = df["ultima_venda"].apply(_fmt_data)
        return df.sort_values("valor_imobilizado", ascending=False).reset_index(drop=True)
    except Exception as _e_db:
        _avisar_erro_banco('produtos parados', _e_db)
    return pd.DataFrame()


# ══════════════════════════════════════════════════════════════════════════════
# COBERTURA DE ESTOQUE — velocidade de vendas × estoque disponível
# ══════════════════════════════════════════════════════════════════════════════
#
# SEMÂNTICA DE vendas_historico.qtd_vendida (validada nos dados reais em 06/2026):
# os valores são INCREMENTAIS por upload, não acumulados. Prova: qtd_estoque do
# snapshot cai exatamente pelo qtd_vendida entre uploads consecutivos (ex.:
# HERBICIDA MIRANT 02/03→03/03: vendida=46, estoque 371→325; 03/03→03/04:
# vendida=26, estoque 325→299) e os valores oscilam para cima e para baixo sem
# nunca crescer monotonicamente dentro de um período. Logo, a venda de uma
# janela de tempo é a SOMA direta dos registros dessa janela.

_FAIXAS_COBERTURA = {
    "RUPTURA":  {"cor": "#FF5A5A", "icone": "🚨", "desc": "< 1 mês"},
    "ATENÇÃO":  {"cor": "#FFB020", "icone": "⚠️", "desc": "1–2 meses"},
    "SAUDÁVEL": {"cor": "#4CC38A", "icone": "✅", "desc": "2–6 meses"},
    "EXCESSO":  {"cor": "#7B9BFF", "icone": "📦", "desc": "> 6 meses"},
    "MORTO":    {"cor": "#A3A5AB", "icone": "💀", "desc": "0 vendas 180d"},
}

# ── Dimensão CLASSE VETERINÁRIA (tabela classificacao_vet) ────────────────────
# A dimensão só aparece quando a categoria selecionada na aba 📉 Cobertura é
# veterinária. O BI grava o grupo com grafias diferentes — todas equivalem a
# MEDICAMENTOS. Para cobrir grupos veterinários mais finos (VERMIFUGOS,
# VACINA AFTOSA…), basta acrescentá-los aqui.
_CATEGORIAS_VET_COBERTURA = frozenset({
    "MEDICAMENTOS", "MEDICAMENTOS VETERINÁRIOS", "MEDICAMENTOS VETERINARIOS",
})
_CLASSE_VET_SEM = "SEM CLASSIFICAÇÃO"
# Faixas que contam como problema no resumo por classe (CRÍTICO / BAIXO)
_FAIXA_CRITICA = "RUPTURA"
_FAIXA_BAIXA = "ATENÇÃO"
# Sugestões dos selects do expander de classificação — texto livre continua
# permitido, então a lista é só um atalho para o padrão da casa.
_CLASSES_VET_SUGERIDAS = [
    "Vermífugo", "Antibiótico", "Anti-inflamatório", "Antiparasitário externo",
    "Carrapaticida/Mosquicida", "Vacina", "Soro", "Hormônio/Reprodução",
    "Vitamina/Suplemento", "Anestésico/Analgésico", "Antitóxico",
    "Homeopático", "Pomada/Unguento", "Identificação animal", "Material",
]
_ESPECIES_VET = [
    "Bovinos", "Equinos", "Suínos", "Aves", "Ovinos/Caprinos",
    "Cães e Gatos", "Multiespécie", "Material",
]
_SEGMENTOS_VET = ["Corte", "Leite", "Corte e leite"]


def salvar_classificacao_vet(codigos: list, classe: str, especie: str = "",
                             segmento: str = "", obs: str = "",
                             origem: str = "manual", confianca: str = "") -> tuple:
    """Grava (ou substitui) a classificação veterinária dos códigos informados."""
    classe = (classe or "").strip()
    if not classe:
        return (False, "Informe a classe.")
    codigos = [str(c).strip().upper() for c in codigos if str(c).strip()]
    if not codigos:
        return (False, "Selecione ao menos um produto.")
    agora = datetime.now(tz=_BRT).strftime("%Y-%m-%d %H:%M:%S")
    try:
        conn = get_db()
        for cod in codigos:
            conn.execute(
                "INSERT OR REPLACE INTO classificacao_vet "
                "(codigo, classe, especie, segmento, origem, confianca, obs, atualizado_em) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (cod, classe, (especie or "").strip(), (segmento or "").strip(),
                 origem, confianca, (obs or "").strip(), agora),
            )
        conn.commit()
        sync_db()
    except Exception as e:
        return (False, f"Erro ao gravar classificação: {_msg_erro_banco(e)}")
    return (True, f"{len(codigos)} produto(s) classificado(s) como **{classe}**.")

# Nomes em validade_lotes vêm com prefixo de código do BI ("100235440 - FUNGICIDA
# FOX XPRO 20L"); estoque_mestre guarda só o nome. Remover o prefixo antes do
# match por _pnorm cobre 265/267 produtos da tabela de validade.
_RE_VAL_PREFIX = re.compile(r"^\s*[A-Z0-9\-]{3,20}\s*[-–]\s*(.+)$", re.IGNORECASE)


def _nome_validade_key(nome: str) -> str:
    """Chave de match para validade_lotes ↔ estoque_mestre (sem prefixo/acentos)."""
    s = str(nome).strip()
    m = _RE_VAL_PREFIX.match(s)
    return _pnorm(m.group(1) if m else s)


@st.cache_data(ttl=1800)
def get_cobertura_estoque() -> pd.DataFrame:
    """Classifica cada produto do estoque por cobertura (meses de estoque vs. venda).

    Uma única query agregada (padrão anti-N+1): vendas de 90/180 dias e faltas
    abertas são pré-agregadas em CTEs e juntadas ao estoque_mestre por código.

    ESTOQUE DISPONÍVEL: a intenção é usar o que está fisicamente no armazém
    (qtd_fisica). Porém divergências de 'falta' registradas manualmente
    (registrar_divergencia_manual) NÃO baixam qtd_fisica — só a contagem
    (atualizar_item_contagem) baixa. Por isso: se qtd_fisica ainda é igual a
    qtd_sistema, aplicamos os deltas de falta abertos por cima; se qtd_fisica
    já diverge, a contagem já refletiu a falta e usar qtd_fisica direto evita
    dupla contagem.
    """
    cols = ["codigo", "produto", "categoria", "qtd_disponivel", "vendas_90d",
            "vendas_180d", "velocidade_mensal", "cobertura_meses", "faixa", "esfriando",
            "classe", "especie", "segmento"]
    hoje = datetime.now(tz=_BRT).date()
    d90 = (hoje - timedelta(days=90)).isoformat()
    d180 = (hoje - timedelta(days=180)).isoformat()
    try:
        rows = get_db().execute("""
            WITH vendas_agg AS (
                SELECT UPPER(TRIM(codigo)) AS cod,
                       SUM(CASE WHEN data_upload >= ? THEN qtd_vendida ELSE 0 END) AS v90,
                       SUM(CASE WHEN data_upload >= ? THEN qtd_vendida ELSE 0 END) AS v180
                  FROM vendas_historico
                 GROUP BY UPPER(TRIM(codigo))
            ),
            faltas_abertas AS (
                SELECT UPPER(TRIM(codigo)) AS cod, SUM(delta) AS delta_falta
                  FROM divergencias
                 WHERE status = 'falta'
                 GROUP BY UPPER(TRIM(codigo))
            ),
            classif_vet AS (
                SELECT UPPER(TRIM(codigo)) AS cod, classe, especie, segmento
                  FROM classificacao_vet
            )
            SELECT e.codigo, e.produto, e.categoria,
                   e.qtd_sistema, e.qtd_fisica,
                   COALESCE(v.v90, 0)  AS vendas_90d,
                   COALESCE(v.v180, 0) AS vendas_180d,
                   COALESCE(f.delta_falta, 0) AS delta_falta,
                   COALESCE(c.classe, '')   AS classe,
                   COALESCE(c.especie, '')  AS especie,
                   COALESCE(c.segmento, '') AS segmento
              FROM estoque_mestre e
              LEFT JOIN vendas_agg    v ON v.cod = UPPER(TRIM(e.codigo))
              LEFT JOIN faltas_abertas f ON f.cod = UPPER(TRIM(e.codigo))
              LEFT JOIN classif_vet   c ON c.cod = UPPER(TRIM(e.codigo))
        """, (d90, d180)).fetchall()
    except Exception as e:
        st.warning(f"⚠️ Erro ao calcular cobertura: {_msg_erro_banco(e)}")
        return pd.DataFrame(columns=cols)
    if not rows:
        return pd.DataFrame(columns=cols)

    df = pd.DataFrame(rows, columns=["codigo", "produto", "categoria", "qtd_sistema",
                                     "qtd_fisica", "vendas_90d", "vendas_180d", "delta_falta",
                                     "classe", "especie", "segmento"])
    # Produto sem linha em classificacao_vet cai no balde SEM CLASSIFICAÇÃO
    for _c in ("classe", "especie", "segmento"):
        df[_c] = df[_c].fillna("").astype(str).str.strip()
    df.loc[df["classe"] == "", "classe"] = _CLASSE_VET_SEM
    if _PRODUTOS_IGNORADOS:
        df = df[~df["produto"].str.strip().str.upper().isin(_PRODUTOS_IGNORADOS)]

    def _disponivel(r) -> int:
        fis = int(r["qtd_fisica"] or 0)
        if fis != int(r["qtd_sistema"] or 0):
            return max(fis, 0)  # contagem já baixou a falta em qtd_fisica
        return max(fis + int(r["delta_falta"] or 0), 0)  # delta_falta é negativo

    df["qtd_disponivel"] = df.apply(_disponivel, axis=1)
    df["velocidade_mensal"] = df["vendas_90d"] / 3.0
    df["cobertura_meses"] = df.apply(
        lambda r: r["qtd_disponivel"] / r["velocidade_mensal"] if r["velocidade_mensal"] > 0 else float("nan"),
        axis=1,
    )

    def _classificar(r) -> tuple:
        disp, vel, cob = r["qtd_disponivel"], r["velocidade_mensal"], r["cobertura_meses"]
        if r["vendas_90d"] == 0:
            if disp > 0:
                # "esfriando" = vendeu entre 90 e 180 dias atrás, mas zerou nos últimos 90
                return ("MORTO", r["vendas_180d"] > 0)
            return ("", False)  # sem estoque e sem giro: fora da análise
        if vel >= 1:
            if cob < 1:
                return ("RUPTURA", False)
            if cob < 2:
                return ("ATENÇÃO", False)
            if cob > 6:
                return ("EXCESSO", False)
        # Faixa padrão: cobertura 2–6 meses e vendedores lentos (< 1 un/mês),
        # para os quais RUPTURA/ATENÇÃO/EXCESSO não se aplicam por definição.
        return ("SAUDÁVEL", False)

    df[["faixa", "esfriando"]] = df.apply(_classificar, axis=1, result_type="expand")
    df = df[df["faixa"] != ""].copy()
    return df[cols].reset_index(drop=True)


@st.cache_data(ttl=1800)
def get_esquecidos_com_validade(dias_min: int) -> pd.DataFrame:
    """Herbicidas, fungicidas, inseticidas, inoculantes e fertilizantes sem movimentação há ≥ dias_min, com validade."""
    _GRUPOS_ALVO = ("HERBICID", "FUNGICID", "INSETICID", "INOCULAN", "BIOLOGIC", "ADUBO", "FERTILIZ", "MATURAD")
    try:
        hoje = datetime.now(tz=_BRT).date()
        rows = get_db().execute("""
            SELECT
                e.codigo,
                e.produto,
                e.categoria AS grupo,
                e.qtd_sistema AS qtd_estoque,
                COALESCE(MAX(v.data_upload), '') AS ultima_venda
            FROM estoque_mestre e
            LEFT JOIN vendas_historico v ON v.codigo = e.codigo
            WHERE e.qtd_sistema > 0
            GROUP BY e.codigo
        """).fetchall()
        if not rows:
            return pd.DataFrame()

        df = pd.DataFrame(rows, columns=["codigo", "produto", "grupo", "qtd_estoque", "ultima_venda"])

        # Filtrar grupos alvo
        mask = df["grupo"].str.upper().str.contains("|".join(_GRUPOS_ALVO), na=False)
        df = df[mask].copy()

        def _dias(ultima: str) -> int:
            if not ultima:
                return 9999
            try:
                return (hoje - date.fromisoformat(ultima)).days
            except Exception:
                return 9999

        # Normaliza nome do produto (remove prefixo tipo "CODE - " se existir)
        def _chave_produto(nome: str) -> str:
            if " - " in nome:
                nome = nome.split(" - ", 1)[1]
            return nome.strip().upper()

        df["dias_parado"] = df["ultima_venda"].apply(_dias)
        df["_nome_chave"] = df["produto"].apply(_chave_produto)

        # Deduplica por nome normalizado: se qualquer código do produto foi vendido
        # recentemente, todos os códigos desse produto saem dos "esquecidos".
        _min_dias = df.groupby("_nome_chave")["dias_parado"].transform("min")
        df = df[_min_dias >= dias_min].copy()

        if df.empty:
            return df

        # Buscar validade_lotes
        try:
            vl_rows = get_db().execute(
                "SELECT produto, lote, vencimento, quantidade FROM validade_lotes"
            ).fetchall()
        except Exception as _e_db:
            _avisar_erro_banco('lotes de validade (produtos esquecidos)', _e_db)
            vl_rows = []

        if vl_rows:
            df_val = pd.DataFrame(vl_rows, columns=["vl_produto", "lote", "vencimento", "qtd_lote"])
            df_val["vencimento"] = pd.to_datetime(df_val["vencimento"], errors="coerce")
            df_val["vl_chave"] = df_val["vl_produto"].str.upper().str.strip()

            df["em_chave"] = df["_nome_chave"]

            # Mapa: chave → validade mais próxima (menor vencimento válido)
            vl_map: dict = {}
            for _, r in df_val.iterrows():
                k = r["vl_chave"]
                if k not in vl_map or (
                    pd.notna(r["vencimento"]) and (
                        pd.isna(vl_map[k]["vencimento"]) or r["vencimento"] < vl_map[k]["vencimento"]
                    )
                ):
                    vl_map[k] = {"lote": r["lote"], "vencimento": r["vencimento"]}

            def _get_validade(chave: str) -> dict:
                if chave in vl_map:
                    return vl_map[chave]
                # Busca parcial (substring)
                for k, v in vl_map.items():
                    if len(chave) >= 6 and len(k) >= 6 and (chave in k or k in chave):
                        return v
                return {"lote": "", "vencimento": pd.NaT}

            validades = df["em_chave"].apply(_get_validade)
            df["lote"] = validades.apply(lambda x: x["lote"])
            df["vencimento"] = validades.apply(lambda x: x["vencimento"])
        else:
            df["lote"] = ""
            df["vencimento"] = pd.NaT

        def _fmt_data(s: str) -> str:
            if not s:
                return "Nunca"
            try:
                return datetime.strptime(s, "%Y-%m-%d").strftime("%d/%m/%Y")
            except Exception:
                return s

        df["ultima_venda_fmt"] = df["ultima_venda"].apply(_fmt_data)
        return df.sort_values("dias_parado", ascending=False).reset_index(drop=True)
    except Exception as _e_db:
        _avisar_erro_banco('esquecidos com validade', _e_db)
    return pd.DataFrame()


@st.cache_data(ttl=1800)
def get_giro_ruptura_grupos(data_inicio: str, data_fim: str) -> pd.DataFrame:
    """Retorna taxa de giro e % de ruptura por grupo de produtos."""
    try:
        rows = get_db().execute("""
            SELECT
                grupo,
                SUM(qtd_vendida) AS total_vendido,
                AVG(CASE WHEN qtd_estoque <= 0 THEN 1.0 ELSE 0.0 END) AS pct_ruptura_raw
            FROM vendas_historico
            WHERE data_upload >= ? AND data_upload <= ?
            GROUP BY grupo
        """, (data_inicio, data_fim)).fetchall()

        stock_rows = get_db().execute("""
            SELECT categoria AS grupo, SUM(qtd_sistema) AS qtd_estoque
            FROM estoque_mestre
            GROUP BY categoria
        """).fetchall()
        stock_map = {r[0]: (r[1] or 0) for r in stock_rows}

        try:
            valor_rows = get_db().execute(
                "SELECT grupo, SUM(valor) FROM validade_lotes GROUP BY grupo"
            ).fetchall()
            valor_map = {r[0]: float(r[1] or 0) for r in valor_rows if r[0]}
        except Exception as _e_db:
            _avisar_erro_banco('giro e ruptura por grupo', _e_db)
            valor_map = {}

        if rows:
            records = []
            for grupo, total_vendido, pct_ruptura_raw in rows:
                qtd_estoque = max(stock_map.get(grupo, 0), 1)
                taxa_giro = round(float(total_vendido) / qtd_estoque, 3)
                pct_ruptura = round(float(pct_ruptura_raw or 0) * 100, 1)
                valor = valor_map.get(grupo, 0) or float(stock_map.get(grupo, 0))
                records.append({
                    "grupo": grupo,
                    "taxa_giro": taxa_giro,
                    "pct_ruptura": pct_ruptura,
                    "total_vendido": int(total_vendido),
                    "qtd_estoque": qtd_estoque,
                    "valor_estoque": valor,
                })
            return pd.DataFrame(records)
    except Exception as _e_db:
        _avisar_erro_banco('giro e ruptura por grupo', _e_db)
    return pd.DataFrame()


# ══════════════════════════════════════════════════════════════════════════════
# UTILITÁRIOS — normalização de quantidades
# ══════════════════════════════════════════════════════════════════════════════

def _area_filme(produto: str) -> int:
    """Retorna a área (m²) de um rolo de filme a partir do nome do produto.
    Ex: 'FILME AGRICOLA 200MICR 12X50M' → 600.
    Retorna 1 para produtos que não são filmes com dimensão no nome."""
    if "FILME" not in produto.upper():
        return 1
    m = re.search(r"(\d+)[Xx](\d+)M", produto)
    if m:
        area = int(m.group(1)) * int(m.group(2))
        return area if area > 0 else 1
    return 1


def _normalizar_qtd_filme(df: pd.DataFrame, col_produto: str = "produto", col_qtd: str = "total_vendido") -> pd.DataFrame:
    """Divide qtd_vendida pela área do rolo para obter unidades reais de filme agrícola."""
    if df.empty:
        return df
    df = df.copy()
    areas = df[col_produto].apply(_area_filme)
    df[col_qtd] = (df[col_qtd] / areas).round().astype(int)
    return df


# ══════════════════════════════════════════════════════════════════════════════
# PLOTLY — tema dark consistente com o dashboard
# ══════════════════════════════════════════════════════════════════════════════

_PLOTLY_LAYOUT = dict(
    paper_bgcolor="rgba(0,0,0,0)",
    plot_bgcolor="rgba(0,0,0,0)",
    font=dict(family="IBM Plex Sans, sans-serif", color="#F2F2F2", size=11),
    margin=dict(l=10, r=10, t=40, b=10),
    transition=dict(duration=800, easing="cubic-in-out"),
)

_DEFAULT_LEGEND = dict(
    bgcolor="rgba(28,29,33,0.8)", bordercolor="#2E3036", borderwidth=1,
    font=dict(size=10, color="#C8C9CC"),
)

_GROUP_COLORS = {
    "HERBICIDAS": "#7B9BFF", "INSETICIDAS": "#4CC38A",
    "ADUBOS FOLIARES": "#B69CFF", "ADUBOS QUÍMICOS": "#B69CFF",
    "FUNGICIDAS": "#FFB020", "MATURADORES": "#3CCFBF",
    "BIOLOGICOS E INOCULANTES": "#4CC38A", "SEMENTES DE MILHO": "#FFB020",
    "SUPLEMENTO MINERAL": "#ec4899", "LONAS": "#B69CFF",
    "ANTIBIOTICOS/ANTI-INFLAMATORIO": "#f472b6",
    "ACESSORIOS DE CERCA ELETRICA": "#B69CFF",
    "ADJUVANTES/ESPALHANTES ADESIVO": "#3CCFBF",
}


def _get_color(grupo: str) -> str:
    return _GROUP_COLORS.get(grupo, "#A3A5AB")


def _build_df_zerados(df_vendas: pd.DataFrame) -> pd.DataFrame:
    """Retorna DataFrame com produtos zerados que venderam, sem duplicatas por nome equivalente."""
    df_zero = df_vendas[
        (df_vendas["qtd_estoque"] <= 0) & (df_vendas["qtd_vendida"] > 0)
    ].sort_values("qtd_vendida", ascending=False)

    if df_zero.empty:
        return df_zero

    # Remover duplicatas: produtos zerados que têm equivalente com estoque
    # (mesmo produto cadastrado com código diferente que ainda tem estoque)
    _PREFIXOS_CATEGORIA = {
        "HERBICIDA", "FUNGICIDA", "INSETICIDA", "ACARICIDA", "NEMATICIDA",
        "ADJUVANTE", "FERTILIZANTE", "REGULADOR", "ESTIMULANTE", "INOCULANTE",
        "SEMENTE", "SEM", "BIOLOGICO", "BIOLÓGICO", "ADUBO", "DEFENSIVO",
        "MICRONUTRIENTE", "ENXOFRE", "CALCARIO", "CALCÁRIO",
    }

    def _core_nome(nome: str) -> str:
        palavras = nome.upper().strip().split()
        while palavras and palavras[0] in _PREFIXOS_CATEGORIA:
            palavras = palavras[1:]
        return " ".join(palavras)

    try:
        _em_rows = get_db().execute(
            "SELECT produto FROM estoque_mestre WHERE qtd_sistema > 0"
        ).fetchall()
        _em_cores = {_core_nome(r[0]) for r in _em_rows if r[0]}
        if _em_cores:
            def _tem_duplicata_com_estoque(nome: str) -> bool:
                core = _core_nome(nome)
                if not core or len(core) < 6:
                    return False
                if core in _em_cores:
                    return True
                for em_core in _em_cores:
                    if len(em_core) >= 6 and (core in em_core or em_core in core):
                        return True
                return False

            df_zero = df_zero[~df_zero["produto"].apply(_tem_duplicata_com_estoque)]
    except Exception:
        pass

    return df_zero


def build_vendas_tab(df_vendas: pd.DataFrame):
    """Renderiza a aba completa de gráficos de vendas."""
    if df_vendas.empty:
        st.info("📊 Nenhum dado de vendas carregado ainda. Faça upload de uma planilha de vendas para ativar os gráficos.")
        return

    _periodo_vendas = get_periodo_vendas()

    # ── Converter lonas com dimensões de m² → unidades antes de agregar ──
    df_vendas = df_vendas.copy()

    def _conv_lona(r):
        if r["grupo"] == "LONAS":
            m = _RE_LONA_DIM.search(str(r["produto"]))
            if m:
                area = (float(m.group(1).replace(",", "."))
                        * float(m.group(2).replace(",", ".")))
                if area > 0:
                    return max(1, round(r["qtd_vendida"] / area))
        return r["qtd_vendida"]

    df_vendas["qtd_vendida"] = df_vendas.apply(_conv_lona, axis=1)

    # ── Dados agregados por grupo ────────────────────────────────────────
    df_grupo = df_vendas.groupby("grupo", as_index=False).agg(
        qtd_vendida=("qtd_vendida", "sum"),
        qtd_estoque=("qtd_estoque", "sum"),
        produtos=("codigo", "nunique"),
    ).sort_values("qtd_vendida", ascending=False)

    total_vendido = int(df_grupo["qtd_vendida"].sum())
    total_estoque = int(df_grupo["qtd_estoque"].sum())
    total_skus = int(df_vendas["codigo"].nunique())
    n_zerados = int((df_vendas["qtd_estoque"] <= 0).sum())
    pct_ruptura = round((n_zerados / max(total_skus, 1)) * 100)

    # ── KPIs ─────────────────────────────────────────────────────────────
    st.markdown(f"""
    <div class="stat-row">
        <div class="stat-card"><div class="stat-value">{total_vendido:,}</div><div class="stat-label">Vendidos</div></div>
        <div class="stat-card"><div class="stat-value blue">{total_skus}</div><div class="stat-label">Produtos</div></div>
        <div class="stat-card"><div class="stat-value red">{n_zerados}</div><div class="stat-label">Zerados</div></div>
        <div class="stat-card"><div class="stat-value amber">{pct_ruptura}%</div><div class="stat-label">Ruptura</div></div>
    </div>
    """.replace(",", "."), unsafe_allow_html=True)

    # ── Sub-tabs de gráficos ─────────────────────────────────────────────
    vt1, vt2, vt3, vt4, vt5 = st.tabs(["📊 Por Grupo", "🚨 Estoque Crítico", "🔥 Taxa de Giro", "🏆 Top Produtos", "🌿 Esquecidos"])

    # ══════════════════════════════════════════════════════════════════════
    # TAB 1 — VENDAS POR GRUPO
    # ══════════════════════════════════════════════════════════════════════
    with vt1:
        top_n = min(14, len(df_grupo))
        df_top = df_grupo.head(top_n)

        # Bar chart horizontal — vendas por grupo
        fig_bar = go.Figure()
        fig_bar.add_trace(go.Bar(
            y=df_top["grupo"], x=df_top["qtd_vendida"],
            orientation="h",
            marker=dict(
                color=[_get_color(g) for g in df_top["grupo"]],
                line=dict(width=0),
                cornerradius=4,
            ),
            text=df_top["qtd_vendida"].apply(lambda v: f"{v:,.0f}".replace(",", ".")),
            textposition="outside", textfont=dict(size=10, color="#C8C9CC"),
            hovertemplate="<b>%{y}</b><br>Vendido: %{x:,.0f}<extra></extra>",
        ))
        fig_bar.update_layout(
            **_PLOTLY_LAYOUT,
            title=dict(text="Quantidade Vendida por Grupo", font=dict(size=14, color="#F2F2F2")),
            height=max(350, top_n * 32),
            yaxis=dict(autorange="reversed", gridcolor="rgba(0,0,0,0)"),
            xaxis=dict(gridcolor="#2E3036", title=None),
            showlegend=False,
        )
        st.plotly_chart(fig_bar, use_container_width=True, config={"displayModeBar": False, "editable": False, "scrollZoom": False})

        # Dois gráficos lado a lado
        c1, c2 = st.columns(2)

        with c1:
            # Donut — distribuição %
            fig_pie = go.Figure(go.Pie(
                labels=df_top["grupo"].head(8),
                values=df_top["qtd_vendida"].head(8),
                hole=0.55,
                marker=dict(colors=[_get_color(g) for g in df_top["grupo"].head(8)]),
                textinfo="percent",
                textfont=dict(size=10, color="#111111"),
                hovertemplate="<b>%{label}</b><br>%{value:,.0f} un<br>%{percent}<extra></extra>",
            ))
            fig_pie.update_layout(
                **_PLOTLY_LAYOUT,
                title=dict(text="Distribuição % Vendas", font=dict(size=13, color="#C8C9CC")),
                height=320, showlegend=True,
                legend=dict(font=dict(size=9), orientation="h", y=-0.15),
            )
            st.plotly_chart(fig_pie, use_container_width=True, config={"displayModeBar": False, "editable": False, "scrollZoom": False})

        with c2:
            # Grouped bar — vendido vs estoque
            fig_vs = go.Figure()
            df8 = df_top.head(8)
            fig_vs.add_trace(go.Bar(
                name="Vendido", x=df8["grupo"], y=df8["qtd_vendida"],
                marker=dict(color="#4CC38A", cornerradius=3, opacity=0.85),
            ))
            fig_vs.add_trace(go.Bar(
                name="Estoque", x=df8["grupo"], y=df8["qtd_estoque"],
                marker=dict(color="#7B9BFF", cornerradius=3, opacity=0.5),
            ))
            fig_vs.update_layout(
                **_PLOTLY_LAYOUT, barmode="group",
                title=dict(text="Vendido vs Estoque", font=dict(size=13, color="#C8C9CC")),
                height=320,
                xaxis=dict(tickangle=-35, tickfont=dict(size=8), gridcolor="rgba(0,0,0,0)"),
                legend=dict(orientation="h", y=1.12, font=dict(size=10)),
            )
            st.plotly_chart(fig_vs, use_container_width=True, config={"displayModeBar": False, "editable": False, "scrollZoom": False})

    # ══════════════════════════════════════════════════════════════════════
    # TAB 2 — ESTOQUE CRÍTICO
    # ══════════════════════════════════════════════════════════════════════
    with vt2:
        # Produtos com estoque zerado que venderam
        df_zero = _build_df_zerados(df_vendas)
        # Produtos com estoque < 50% do vendido
        df_crit = df_vendas[
            (df_vendas["qtd_estoque"] > 0) &
            (df_vendas["qtd_estoque"] < df_vendas["qtd_vendida"] * 0.5) &
            (df_vendas["qtd_vendida"] > 10)
        ].copy()
        # Ordenar por dias de cobertura (menor = mais urgente)
        df_crit["dias_cobertura"] = df_crit["qtd_estoque"] / (df_crit["qtd_vendida"] / 30)
        df_crit = df_crit.sort_values("dias_cobertura", ascending=True)

        kc1, kc2, kc3 = st.columns(3)
        with kc1:
            st.markdown(f"""<div class="stat-card"><div class="stat-value red">{len(df_zero)}</div>
            <div class="stat-label">💀 Zerados c/ vendas</div></div>""", unsafe_allow_html=True)
        with kc2:
            st.markdown(f"""<div class="stat-card"><div class="stat-value amber">{len(df_crit)}</div>
            <div class="stat-label">🔥 Crítico &lt;50%</div></div>""", unsafe_allow_html=True)
        with kc3:
            total_alert = len(df_zero) + len(df_crit)
            st.markdown(f"""<div class="stat-card"><div class="stat-value purple">{total_alert}</div>
            <div class="stat-label">⚡ Total Alertas</div></div>""", unsafe_allow_html=True)

        # Combinar e mostrar top 25 ordenado por estoque restante (menor = mais urgente)
        df_alerta = pd.concat([
            df_zero.head(15).assign(nivel="ZERADO", dias_cobertura=0.0),
            df_crit.head(15).assign(nivel="CRÍTICO"),
        ]).sort_values(
            ["qtd_estoque", "qtd_vendida"],
            ascending=[True, False],  # menor estoque primeiro; desempate por maior venda
        ).head(25)

        if not df_alerta.empty:
            # Bar chart horizontal com cores de severidade
            colors = ["#FF5A5A" if n == "ZERADO" else "#FFB020" for n in df_alerta["nivel"]]
            nomes = df_alerta["produto"].apply(lambda p: p[:35] + "…" if len(p) > 35 else p)
            estoque_x = df_alerta["qtd_estoque"].clip(lower=0)

            fig_alert = go.Figure()
            fig_alert.add_trace(go.Bar(
                y=nomes, x=estoque_x, orientation="h",
                marker=dict(color=colors, cornerradius=3),
                text=df_alerta.apply(lambda r: f"Vendido: {int(r['qtd_vendida'])}", axis=1),
                textposition="outside", textfont=dict(size=9, color="#C8C9CC"),
                customdata=df_alerta[["qtd_vendida", "dias_cobertura"]].fillna(0).round(1).values,
                hovertemplate="<b>%{y}</b><br>Estoque: %{x:,.0f}<br>Vendido: %{customdata[0]:,.0f}<br>Cobertura: %{customdata[1]}d<extra></extra>",
            ))
            fig_alert.update_layout(
                **_PLOTLY_LAYOUT,
                title=dict(text="🚨 Produtos com Estoque Crítico — Qtd Restante em Estoque", font=dict(size=13)),
                height=max(400, len(df_alerta) * 28),
                yaxis=dict(autorange="reversed", gridcolor="rgba(0,0,0,0)", tickfont=dict(size=9)),
                xaxis=dict(title="Qtd em Estoque", gridcolor="#2E3036"),
                showlegend=False,
            )
            st.plotly_chart(fig_alert, use_container_width=True, config={"displayModeBar": False, "editable": False, "scrollZoom": False})

            # Tabela detalhada
            with st.expander("📋 Tabela Detalhada — Críticos", expanded=False):
                df_show = df_alerta[["codigo", "produto", "grupo", "qtd_vendida", "qtd_estoque", "nivel"]].copy()
                df_show.columns = ["Código", "Produto", "Grupo", "Vendido", "Estoque", "Nível"]
                st.dataframe(df_show, hide_index=True, use_container_width=True)
        else:
            st.success("Nenhum produto em situação crítica! 🎉")

        # Lista completa de zerados
        if not df_zero.empty:
            with st.expander(f"💀 Lista Completa — Estoque Zerado ({len(df_zero)} produtos)", expanded=False):
                df_zero_show = df_zero[["codigo", "produto", "grupo", "qtd_vendida"]].copy()
                df_zero_show.columns = ["Código", "Produto", "Grupo", "Vendido"]
                df_zero_show = df_zero_show.reset_index(drop=True)
                st.dataframe(df_zero_show, hide_index=True, use_container_width=True, height=400)

    # ══════════════════════════════════════════════════════════════════════
    # TAB 3 — TAXA DE GIRO (BURN RATE)
    # ══════════════════════════════════════════════════════════════════════
    with vt3:
        st.caption(f"Estimativa de dias até zerar estoque no ritmo atual (baseado nos últimos **{_periodo_vendas} dia{'s' if _periodo_vendas != 1 else ''}** de vendas acumuladas)")

        df_burn = df_grupo[df_grupo["qtd_vendida"] > 0].copy()
        df_burn["dias_estoque"] = (df_burn["qtd_estoque"] / df_burn["qtd_vendida"] * _periodo_vendas).round(0).astype(int)
        df_burn = df_burn.sort_values("dias_estoque").head(12)

        if not df_burn.empty:
            colors_burn = [
                "#FF5A5A" if d < 15 else "#FFB020" if d < 30 else "#4CC38A"
                for d in df_burn["dias_estoque"]
            ]

            fig_burn = go.Figure()
            fig_burn.add_trace(go.Bar(
                y=df_burn["grupo"], x=df_burn["dias_estoque"], orientation="h",
                marker=dict(color=colors_burn, cornerradius=4),
                text=df_burn["dias_estoque"].apply(lambda d: f"{d}d"),
                textposition="outside", textfont=dict(size=10, color="#C8C9CC"),
                hovertemplate="<b>%{y}</b><br>Dias restantes: %{x}<br><extra></extra>",
            ))
            # Linhas de referência
            fig_burn.add_shape(
                type="line", x0=15, x1=15, y0=-0.5, y1=len(df_burn)-0.5,
                line=dict(dash="dash", color="#FF5A5A", width=1), yref="y",
            )
            fig_burn.add_annotation(x=15, y=-0.5, text="Urgente", showarrow=False,
                font=dict(size=9, color="#FF5A5A"), yshift=-12)
            fig_burn.add_shape(
                type="line", x0=30, x1=30, y0=-0.5, y1=len(df_burn)-0.5,
                line=dict(dash="dash", color="#FFB020", width=1), yref="y",
            )
            fig_burn.add_annotation(x=30, y=-0.5, text="Atenção", showarrow=False,
                font=dict(size=9, color="#FFB020"), yshift=-12)
            fig_burn.update_layout(
                **_PLOTLY_LAYOUT,
                title=dict(text="🔥 Dias de Estoque Restante por Grupo", font=dict(size=14)),
                height=max(350, len(df_burn) * 35),
                yaxis=dict(autorange="reversed", gridcolor="rgba(0,0,0,0)"),
                xaxis=dict(title="Dias", gridcolor="#2E3036"),
                showlegend=False,
            )
            st.plotly_chart(fig_burn, use_container_width=True, config={"displayModeBar": False, "editable": False, "scrollZoom": False})

            # Info box
            urgentes = df_burn[df_burn["dias_estoque"] < 15]["grupo"].tolist()
            if urgentes:
                st.error(f"⚡ **Reposição urgente** (<15 dias): {', '.join(urgentes)}")

            atencao = df_burn[(df_burn["dias_estoque"] >= 15) & (df_burn["dias_estoque"] < 30)]["grupo"].tolist()
            if atencao:
                st.warning(f"⚠️ **Atenção** (15-30 dias): {', '.join(atencao)}")

    # ══════════════════════════════════════════════════════════════════════
    # TAB 4 — TOP PRODUTOS
    # ══════════════════════════════════════════════════════════════════════
    with vt4:
        col_filter, _ = st.columns([1, 2])
        with col_filter:
            grupos_disp = ["TODOS"] + sorted(df_vendas["grupo"].unique().tolist())
            grupo_sel = st.selectbox("Filtrar por grupo:", grupos_disp, key="vendas_filtro_grupo")

        df_prod = df_vendas.copy()
        if grupo_sel != "TODOS":
            df_prod = df_prod[df_prod["grupo"] == grupo_sel]

        df_top_prod = df_prod.nlargest(15, "qtd_vendida").reset_index(drop=True)

        if not df_top_prod.empty:
            nomes = df_top_prod["produto"].apply(lambda p: p[:40] + "…" if len(p) > 40 else p)
            fig_top = go.Figure()
            fig_top.add_trace(go.Bar(
                y=nomes, x=df_top_prod["qtd_vendida"], orientation="h",
                marker=dict(
                    color=[_get_color(g) for g in df_top_prod["grupo"]],
                    cornerradius=4,
                ),
                text=df_top_prod["qtd_vendida"].apply(lambda v: f"{v:,.0f}".replace(",", ".")),
                textposition="outside", textfont=dict(size=9, color="#C8C9CC"),
                hovertemplate="<b>%{y}</b><br>Vendido: %{x:,.0f}<br><extra></extra>",
            ))
            fig_top.update_layout(
                **_PLOTLY_LAYOUT,
                title=dict(text=f"🏆 Top 15 Produtos — {grupo_sel}", font=dict(size=14)),
                height=max(380, len(df_top_prod) * 30),
                yaxis=dict(autorange="reversed", gridcolor="rgba(0,0,0,0)", tickfont=dict(size=9)),
                xaxis=dict(title="Qtd Vendida", gridcolor="#2E3036"),
                showlegend=False,
            )
            st.plotly_chart(fig_top, use_container_width=True, config={"displayModeBar": False, "editable": False, "scrollZoom": False})

            # Scatter vendido vs estoque
            fig_scatter = go.Figure()
            for g in df_prod["grupo"].unique():
                dg = df_prod[df_prod["grupo"] == g]
                fig_scatter.add_trace(go.Scatter(
                    x=dg["qtd_vendida"], y=dg["qtd_estoque"],
                    mode="markers", name=g[:15],
                    marker=dict(
                        color=_get_color(g), size=8, opacity=0.7,
                        line=dict(width=1, color="#111214"),
                    ),
                    hovertemplate="<b>%{text}</b><br>Vendido: %{x}<br>Estoque: %{y}<extra></extra>",
                    text=df_prod.loc[dg.index, "produto"].apply(lambda p: p[:30]),
                ))
            # Linha de equilíbrio
            max_val = max(df_prod["qtd_vendida"].max(), df_prod["qtd_estoque"].max(), 100)
            fig_scatter.add_trace(go.Scatter(
                x=[0, max_val], y=[0, max_val],
                mode="lines", line=dict(dash="dash", color="#A3A5AB", width=1),
                name="Equilíbrio", showlegend=True,
            ))
            fig_scatter.update_layout(
                **_PLOTLY_LAYOUT,
                title=dict(text="Vendido × Estoque (abaixo da linha = estoque menor que vendas)", font=dict(size=12, color="#C8C9CC")),
                height=380,
                xaxis=dict(title="Qtd Vendida", gridcolor="#2E3036"),
                yaxis=dict(title="Qtd Estoque", gridcolor="#2E3036"),
                legend=dict(font=dict(size=8), orientation="h", y=-0.2),
            )
            st.plotly_chart(fig_scatter, use_container_width=True, config={"displayModeBar": False, "editable": False, "scrollZoom": False})
        else:
            st.info("Nenhum produto encontrado para o filtro selecionado.")

    # ══════════════════════════════════════════════════════════════════════
    # TAB 5 — PRODUTOS ESQUECIDOS (sem movimentação)
    # ══════════════════════════════════════════════════════════════════════
    with vt5:
        st.caption("Herbicidas, Fungicidas, Inseticidas, Inoculantes e Fertilizantes/Adubos sem movimentação de vendas — com datas de validade e estoque atual.")

        col_dias_esq, _ = st.columns([1, 3])
        with col_dias_esq:
            dias_sem_venda = st.slider(
                "Dias mínimos sem venda:", 30, 365, 90, step=30,
                key="esquecidos_dias_slider",
            )

        df_esq = get_esquecidos_com_validade(dias_sem_venda)

        if df_esq.empty:
            st.success(f"Nenhum produto dos grupos alvo sem movimentação há mais de {dias_sem_venda} dias! 🎉")
        else:
            hoje_esq = datetime.now(tz=_BRT).date()

            n_vencidos = 0
            n_proximos = 0
            if "vencimento" in df_esq.columns:
                _val_datas = df_esq["vencimento"].dropna()
                n_vencidos = int((_val_datas < pd.Timestamp(hoje_esq)).sum())
                n_proximos = int((
                    (_val_datas >= pd.Timestamp(hoje_esq)) &
                    (_val_datas < pd.Timestamp(hoje_esq + timedelta(days=90)))
                ).sum())

            ke1, ke2, ke3, ke4 = st.columns(4)
            with ke1:
                st.markdown(
                    f"""<div class="stat-card"><div class="stat-value amber">{len(df_esq)}</div>
                    <div class="stat-label">🌿 Produtos Parados</div></div>""",
                    unsafe_allow_html=True,
                )
            with ke2:
                total_esq = int(df_esq["qtd_estoque"].sum())
                st.markdown(
                    f"""<div class="stat-card"><div class="stat-value blue">{total_esq:,}</div>
                    <div class="stat-label">📦 Un. Imobilizadas</div></div>""".replace(",", "."),
                    unsafe_allow_html=True,
                )
            with ke3:
                st.markdown(
                    f"""<div class="stat-card"><div class="stat-value red">{n_vencidos}</div>
                    <div class="stat-label">💀 Vencidos</div></div>""",
                    unsafe_allow_html=True,
                )
            with ke4:
                st.markdown(
                    f"""<div class="stat-card"><div class="stat-value purple">{n_proximos}</div>
                    <div class="stat-label">⏰ Vencem em 90d</div></div>""",
                    unsafe_allow_html=True,
                )

            # Filtro por grupo
            col_fg_esq, _ = st.columns([1, 3])
            with col_fg_esq:
                grupos_esq = ["TODOS"] + sorted(df_esq["grupo"].unique().tolist())
                grupo_esq_sel = st.selectbox("Filtrar por grupo:", grupos_esq, key="esquecidos_grupo_sel")

            df_esq_show = df_esq.copy()
            if grupo_esq_sel != "TODOS":
                df_esq_show = df_esq_show[df_esq_show["grupo"] == grupo_esq_sel]

            if not df_esq_show.empty:
                # Gráfico de barras por grupo (apenas quando filtro = TODOS)
                if grupo_esq_sel == "TODOS":
                    df_esq_grupo = df_esq_show.groupby("grupo", as_index=False).agg(
                        qtd_produtos=("codigo", "nunique"),
                    ).sort_values("qtd_produtos", ascending=False)

                    fig_esq = go.Figure()
                    fig_esq.add_trace(go.Bar(
                        y=df_esq_grupo["grupo"], x=df_esq_grupo["qtd_produtos"],
                        orientation="h",
                        marker=dict(
                            color=[_get_color(g) for g in df_esq_grupo["grupo"]],
                            cornerradius=4,
                        ),
                        text=df_esq_grupo["qtd_produtos"],
                        textposition="outside", textfont=dict(size=10, color="#C8C9CC"),
                        hovertemplate="<b>%{y}</b><br>Produtos parados: %{x}<extra></extra>",
                    ))
                    fig_esq.update_layout(
                        **_PLOTLY_LAYOUT,
                        title=dict(text="🌿 SKUs Parados por Grupo (sem vendas)", font=dict(size=14)),
                        height=max(280, len(df_esq_grupo) * 42),
                        yaxis=dict(autorange="reversed", gridcolor="rgba(0,0,0,0)"),
                        xaxis=dict(title="Nº de SKUs parados", gridcolor="#2E3036"),
                        showlegend=False,
                    )
                    st.plotly_chart(fig_esq, use_container_width=True, config={"displayModeBar": False, "editable": False, "scrollZoom": False})

                # Montar tabela detalhada
                df_tabela_esq = df_esq_show[["produto", "grupo", "qtd_estoque", "ultima_venda_fmt", "dias_parado"]].copy()

                has_validade = "vencimento" in df_esq_show.columns and df_esq_show["vencimento"].notna().any()
                if has_validade:
                    def _fmt_venc(d) -> str:
                        try:
                            return pd.Timestamp(d).strftime("%d/%m/%Y") if pd.notna(d) else "—"
                        except Exception:
                            return "—"

                    def _status_val(row) -> str:
                        venc_str = row["Vencimento"]
                        if venc_str == "—":
                            return "—"
                        try:
                            dv = datetime.strptime(venc_str, "%d/%m/%Y").date()
                            dias_v = (dv - hoje_esq).days
                            if dias_v < 0:
                                return "💀 VENCIDO"
                            elif dias_v < 90:
                                return f"⚠️ {dias_v}d"
                            else:
                                return f"✅ {dias_v}d"
                        except Exception:
                            return "—"

                    df_tabela_esq["Vencimento"] = df_esq_show["vencimento"].apply(_fmt_venc)
                    df_tabela_esq.columns = ["Produto", "Grupo", "Estoque", "Última Venda", "Dias Parado", "Vencimento"]
                    df_tabela_esq["Status Val."] = df_tabela_esq.apply(_status_val, axis=1)
                else:
                    df_tabela_esq.columns = ["Produto", "Grupo", "Estoque", "Última Venda", "Dias Parado"]

                st.dataframe(df_tabela_esq, hide_index=True, use_container_width=True, height=450)

                if n_vencidos > 0:
                    st.error(f"💀 **{n_vencidos} produto(s) VENCIDO(S)** na prateleira! Verifique imediatamente.")
                if n_proximos > 0:
                    st.warning(f"⏰ **{n_proximos} produto(s)** vencem nos próximos 90 dias.")
            else:
                st.info("Nenhum produto encontrado para o grupo selecionado.")


# ══════════════════════════════════════════════════════════════════════════════
# INFOGRÁFICOS — aba principal
# ══════════════════════════════════════════════════════════════════════════════

def build_infograficos_tab():
    """Renderiza a aba de infográficos analíticos."""
    try:
        count = get_db().execute("SELECT COUNT(*) FROM vendas_historico").fetchone()[0]
    except Exception:
        count = 0

    if count == 0:
        st.info("📊 Nenhum dado de vendas disponível. Faça upload de uma planilha de vendas para ativar os infográficos.")
        return

    # ── Seletor de período ───────────────────────────────────────────────
    data_min, data_max = get_datas_vendas_range()

    col_di, col_df, col_atalhos = st.columns([2, 2, 3])

    with col_di:
        data_inicio = st.date_input(
            "Data início", value=max(data_min, data_max - timedelta(days=30)),
            min_value=data_min, max_value=data_max, key="inf_data_inicio",
        )
    with col_df:
        data_fim = st.date_input(
            "Data fim", value=data_max,
            min_value=data_min, max_value=data_max, key="inf_data_fim",
        )

    with col_atalhos:
        st.markdown("<div style='padding-top:6px;font-size:0.75rem;color:var(--c-muted);margin-bottom:2px;'>Atalhos rápidos</div>", unsafe_allow_html=True)
        c1, c2, c3, c4 = st.columns(4)

        def _set_periodo(dias):
            st.session_state["inf_data_inicio"] = max(data_min, data_max - timedelta(days=dias))
            st.session_state["inf_data_fim"] = data_max

        for col_btn, dias, label in [(c1, 7, "7d"), (c2, 15, "15d"), (c3, 30, "30d"), (c4, 60, "60d")]:
            with col_btn:
                st.button(label, key=f"inf_atalho_{dias}", use_container_width=True,
                          on_click=_set_periodo, args=(dias,))

    if data_inicio > data_fim:
        st.warning("⚠️ Data início maior que data fim.")
        return

    data_inicio_str = data_inicio.isoformat()
    data_fim_str = data_fim.isoformat()

    # ── Seletor de infográfico (lido antes do render, exibido após o gráfico) ─
    _INF_OPTS = [
        "🔥 Mapa de Calor de Vendas",
        "📊 Mais vs Menos Movimentados",
        "💤 Produtos Parados",
        "⚖️ Giro vs Ruptura por Grupo",
    ]
    infografico = st.session_state.get("inf_selector", _INF_OPTS[0])

    def _render_seletor_inf():
        st.markdown("<hr style='margin:8px 0 4px;border-color:var(--c-line)'>", unsafe_allow_html=True)
        st.selectbox("Infográfico", _INF_OPTS, key="inf_selector", label_visibility="collapsed")

    def _render_lista_zerados_info():
        """Renderiza no fim da aba Info a mesma lista de zerados da aba Vendas."""
        df_vendas_info = get_vendas_historico()
        if df_vendas_info.empty:
            return

        df_zero_info = _build_df_zerados(df_vendas_info)
        with st.expander(
            f"💀 Lista Completa — Estoque Zerado ({len(df_zero_info)} produtos)",
            expanded=False,
        ):
            if df_zero_info.empty:
                st.info("Nenhum produto zerado com vendas no momento.")
                return

            df_zero_show = df_zero_info[["codigo", "produto", "grupo", "qtd_vendida"]].copy()
            df_zero_show.columns = ["Código", "Produto", "Grupo", "Vendido"]
            st.dataframe(
                df_zero_show.reset_index(drop=True),
                hide_index=True,
                use_container_width=True,
                height=400,
            )

    # ════════════════════════════════════════════════════════════════════════
    # INFOGRÁFICO 1 — MAPA DE CALOR
    # ════════════════════════════════════════════════════════════════════════
    if infografico == "🔥 Mapa de Calor de Vendas":
        st.markdown("### 🔥 Mapa de Calor de Vendas por Dia da Semana")
        df_heat = get_vendas_heatmap(data_inicio_str, data_fim_str)

        if df_heat.empty:
            st.info("Nenhuma venda encontrada no período selecionado.")
            _render_seletor_inf()
            st.markdown("")
            _render_lista_zerados_info()
            return

        dias_labels = ["Seg", "Ter", "Qua", "Qui", "Sex", "Sáb", "Dom"]

        pivot = df_heat.pivot_table(
            index="produto", columns="dia_semana",
            values="qtd_vendida", aggfunc="sum", fill_value=0,
        )
        for d in range(7):
            if d not in pivot.columns:
                pivot[d] = 0
        pivot = pivot[[0, 1, 2, 3, 4, 5, 6]]
        pivot.columns = dias_labels
        pivot["_total"] = pivot.sum(axis=1)
        pivot = pivot.sort_values("_total", ascending=False).head(20).drop(columns=["_total"])
        pivot.index = [n[:42] + "…" if len(n) > 42 else n for n in pivot.index]

        fig = go.Figure(data=go.Heatmap(
            z=pivot.values,
            x=dias_labels,
            y=pivot.index.tolist(),
            colorscale=[
                [0.0, "#24262B"],
                [0.25, "#4CC38A"],
                [0.65, "#FFB020"],
                [1.0, "#FF5A5A"],
            ],
            hoverongaps=False,
            hovertemplate="<b>%{y}</b><br>%{x}: <b>%{z} un.</b><extra></extra>",
            colorbar=dict(
                title=dict(text="Qtd", font=dict(color="#C8C9CC")),
                tickfont=dict(color="#C8C9CC"),
            ),
        ))
        fig.update_layout(**_PLOTLY_LAYOUT)
        fig.update_layout(
            height=max(420, len(pivot) * 30 + 90),
            xaxis=dict(side="top", tickfont=dict(color="#F2F2F2")),
            yaxis=dict(autorange="reversed", tickfont=dict(size=10, color="#F2F2F2")),
            margin=dict(l=20, r=20, t=60, b=20),
        )
        st.plotly_chart(fig, use_container_width=True, config={"displayModeBar": False, "editable": False, "scrollZoom": False})
        st.caption(
            f"Top 20 produtos por volume · Período: {data_inicio.strftime('%d/%m/%Y')} a {data_fim.strftime('%d/%m/%Y')}"
        )

    # ════════════════════════════════════════════════════════════════════════
    # INFOGRÁFICO 2 — MAIS vs MENOS MOVIMENTADOS
    # ════════════════════════════════════════════════════════════════════════
    elif infografico == "📊 Mais vs Menos Movimentados":
        st.markdown("### 📊 Produtos Mais vs Menos Movimentados")

        grupos_disp = ["Todos"] + get_grupos_vendas()
        grupo_sel = st.selectbox("Filtrar por grupo", grupos_disp, key="inf_grupo_sel")

        df_mv = get_mais_menos_movimentados(
            data_inicio_str, data_fim_str,
            grupo_sel if grupo_sel != "Todos" else "Todos",
        )

        if df_mv.empty:
            st.info("Nenhuma venda encontrada no período selecionado.")
            _render_seletor_inf()
            st.markdown("")
            _render_lista_zerados_info()
            return

        def _short(s: str, n: int = 35) -> str:
            return s[:n] + "…" if len(s) > n else s

        top10_mais = df_mv.head(10).copy()
        _produtos_mais = set(top10_mais["produto"])
        top10_menos = (
            df_mv[df_mv["total_vendido"] > 0][~df_mv["produto"].isin(_produtos_mais)]
            .tail(10)
            .sort_values("total_vendido")
            .copy()
        )

        fig = go.Figure()

        fig.add_trace(go.Bar(
            y=[_short(p) for p in top10_mais["produto"]],
            x=top10_mais["total_vendido"],
            orientation="h",
            name="Mais vendidos",
            marker_color="#4CC38A",
            hovertemplate="<b>%{y}</b><br>Vendido: <b>%{x} un.</b><extra></extra>",
            text=top10_mais["total_vendido"].astype(str),
            textposition="outside",
            textfont=dict(color="#4CC38A", size=10),
        ))

        fig.add_trace(go.Bar(
            y=[_short(p) for p in top10_menos["produto"]],
            x=-top10_menos["total_vendido"],
            orientation="h",
            name="Menos vendidos",
            marker_color="#FFB020",
            customdata=top10_menos["total_vendido"].values,
            hovertemplate="<b>%{y}</b><br>Vendido: <b>%{customdata} un.</b><extra></extra>",
            text=top10_menos["total_vendido"].astype(str),
            textposition="outside",
            textfont=dict(color="#FFB020", size=10),
        ))

        _max_mais = int(top10_mais["total_vendido"].max()) if not top10_mais.empty else 1
        _max_menos = int(top10_menos["total_vendido"].max()) if not top10_menos.empty else 1
        max_val = max(_max_mais, _max_menos) * 1.35

        fig.update_layout(
            **_PLOTLY_LAYOUT,
            barmode="overlay",
            height=max(520, max(len(top10_mais), len(top10_menos)) * 32 + 130),
            xaxis=dict(
                range=[-max_val, max_val],
                gridcolor="#2E3036",
                title="← Menos vendidos   |   Mais vendidos →",
                tickvals=[int(-max_val * f) for f in [1, 0.75, 0.5, 0.25, 0, -0.25, -0.5, -0.75, -1] if abs(f) <= 1],
                ticktext=[str(abs(int(-max_val * f))) for f in [1, 0.75, 0.5, 0.25, 0, -0.25, -0.5, -0.75, -1] if abs(f) <= 1],
            ),
            yaxis=dict(tickfont=dict(size=9)),
            legend=dict(**_DEFAULT_LEGEND, orientation="h", y=1.05),
            shapes=[dict(
                type="line", x0=0, x1=0,
                y0=-0.5, y1=max(len(top10_mais), len(top10_menos)) - 0.5,
                line=dict(color="#A3A5AB", width=1.5),
            )],
        )
        st.plotly_chart(fig, use_container_width=True, config={"displayModeBar": False, "editable": False, "scrollZoom": False})
        st.caption(
            f"Período: {data_inicio.strftime('%d/%m/%Y')} a {data_fim.strftime('%d/%m/%Y')} · Excluindo produtos sem vendas"
        )

    # ════════════════════════════════════════════════════════════════════════
    # INFOGRÁFICO 3 — PRODUTOS PARADOS
    # ════════════════════════════════════════════════════════════════════════
    elif infografico == "💤 Produtos Parados":
        st.markdown("### 💤 Produtos Parados")

        dias_parado = st.slider(
            "Parado há mais de X dias",
            min_value=7, max_value=180, value=30, step=7,
            format="%d dias", key="inf_dias_parado",
        )

        df_parado = get_produtos_parados(dias_parado)

        if df_parado.empty:
            st.success(f"✅ Nenhum produto parado há mais de {dias_parado} dias com estoque positivo!")
            _render_seletor_inf()
            st.markdown("")
            _render_lista_zerados_info()
            return

        total_parados = len(df_parado)
        valor_total = df_parado["valor_imobilizado"].sum()

        st.markdown(
            f'<div class="stat-row">'
            f'<div class="stat-card"><div class="stat-value red">{total_parados}</div>'
            f'<div class="stat-label">Produtos parados</div></div>'
            f'<div class="stat-card"><div class="stat-value amber">'
            f'R$ {valor_total:,.2f}'.replace(",", "X").replace(".", ",").replace("X", ".") +
            f'</div><div class="stat-label">Valor imobilizado</div></div>'
            f'</div>',
            unsafe_allow_html=True,
        )
        st.markdown("")

        df_display = df_parado[[
            "produto", "grupo", "ultima_venda_fmt", "dias_parado", "qtd_estoque", "valor_imobilizado",
        ]].copy()
        df_display.columns = [
            "Produto", "Grupo", "Último movimento", "Dias parado", "Qtd em estoque", "Valor imobilizado (R$)",
        ]
        df_display["Valor imobilizado (R$)"] = df_display["Valor imobilizado (R$)"].apply(
            lambda x: f"R$ {x:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
        )

        def _style_parado(row):
            bg = "background-color: rgba(255,90,90,0.15);" if row["Dias parado"] > 90 else ""
            return [bg] * len(row)

        styled = df_display.style.apply(_style_parado, axis=1)
        st.dataframe(
            styled, use_container_width=True, hide_index=True,
            height=min(600, len(df_display) * 38 + 55),
        )
        st.caption(
            f"{total_parados} produto(s) sem movimentação há mais de {dias_parado} dias · "
            "Linhas em vermelho = parados há mais de 90 dias"
        )

    # ════════════════════════════════════════════════════════════════════════
    # INFOGRÁFICO 4 — GIRO vs RUPTURA POR GRUPO
    # ════════════════════════════════════════════════════════════════════════
    elif infografico == "⚖️ Giro vs Ruptura por Grupo":
        st.markdown("### ⚖️ Giro vs Ruptura por Grupo de Produto")

        df_gr = get_giro_ruptura_grupos(data_inicio_str, data_fim_str)

        if df_gr.empty:
            st.info("Nenhum dado disponível para o período selecionado.")
            _render_seletor_inf()
            st.markdown("")
            _render_lista_zerados_info()
            return

        med_giro = df_gr["taxa_giro"].median()
        med_ruptura = df_gr["pct_ruptura"].median()

        max_valor_est = df_gr["valor_estoque"].max() or 1
        df_gr["bubble_size"] = (df_gr["valor_estoque"] / max_valor_est * 55 + 10).round(1)

        fig = go.Figure()
        for _, row in df_gr.iterrows():
            cor = _get_color(row["grupo"])
            fig.add_trace(go.Scatter(
                x=[row["taxa_giro"]],
                y=[row["pct_ruptura"]],
                mode="markers+text",
                marker=dict(
                    size=row["bubble_size"],
                    color=cor,
                    opacity=0.78,
                    line=dict(width=1.5, color="rgba(255,255,255,0.25)"),
                ),
                text=[row["grupo"][:22]],
                textposition="top center",
                textfont=dict(size=9, color="#F2F2F2"),
                name=row["grupo"],
                customdata=[[
                    row["grupo"], row["taxa_giro"],
                    row["pct_ruptura"], row["valor_estoque"],
                ]],
                hovertemplate=(
                    "<b>%{customdata[0]}</b><br>"
                    "Taxa de Giro: <b>%{customdata[1]:.3f}</b><br>"
                    "% Ruptura: <b>%{customdata[2]:.1f}%</b><br>"
                    "Valor em Estoque: <b>R$ %{customdata[3]:,.0f}</b>"
                    "<extra></extra>"
                ),
            ))

        max_giro = max(df_gr["taxa_giro"].max() * 1.2, 0.1)
        max_rupt = max(df_gr["pct_ruptura"].max() * 1.2, 5.0)

        fig.add_shape(
            type="line", x0=med_giro, x1=med_giro, y0=0, y1=max_rupt,
            line=dict(color="#8E9096", width=1.5, dash="dash"),
        )
        fig.add_shape(
            type="line", x0=0, x1=max_giro, y0=med_ruptura, y1=med_ruptura,
            line=dict(color="#8E9096", width=1.5, dash="dash"),
        )

        for txt, x_f, y_f, color in [
            ("⭐ Ideal",    (med_giro + max_giro) / 2, med_ruptura / 2,          "#4CC38A"),
            ("🚨 Problema", med_giro / 2,              (med_ruptura + max_rupt) / 2, "#FF5A5A"),
            ("📦 Excesso",  (med_giro + max_giro) / 2, (med_ruptura + max_rupt) / 2, "#FFB020"),
            ("💤 Parado",   med_giro / 2,              med_ruptura / 2,          "#C8C9CC"),
        ]:
            fig.add_annotation(
                x=x_f, y=y_f, text=txt,
                showarrow=False,
                font=dict(size=14, color=color),
                opacity=0.45,
            )

        fig.update_layout(**_PLOTLY_LAYOUT)
        fig.update_layout(
            height=540,
            showlegend=False,
            xaxis=dict(
                title="Taxa de Giro (vendas / estoque)",
                gridcolor="#2E3036",
                range=[0, max_giro],
                zeroline=False,
            ),
            yaxis=dict(
                title="% Ruptura (dias sem estoque)",
                gridcolor="#2E3036",
                range=[0, max_rupt],
                zeroline=False,
            ),
            margin=dict(l=20, r=20, t=40, b=60),
        )
        st.plotly_chart(fig, use_container_width=True, config={"displayModeBar": False, "editable": False, "scrollZoom": False})
        st.caption(
            f"Mediana giro: {med_giro:.3f} · Mediana ruptura: {med_ruptura:.1f}% · "
            f"Tamanho proporcional ao valor em estoque · "
            f"Período: {data_inicio.strftime('%d/%m/%Y')} a {data_fim.strftime('%d/%m/%Y')}"
        )

    # ── Seletor de infográfico (posicionado após o gráfico) ───────────────
    _render_seletor_inf()

    st.markdown("")
    _render_lista_zerados_info()


# ══════════════════════════════════════════════════════════════════════════════
# MAIN APP
# ══════════════════════════════════════════════════════════════════════════════

# ── Header banner + clima ──────────────────────────────────────────────────
_wd_dash = get_weather_forecast_quirinopolis()
_now_dash = datetime.now(tz=_BRT)
_dia_abr_dash = ["Seg","Ter","Qua","Qui","Sex","Sáb","Dom"][_now_dash.weekday()]
_hora_dash = _now_dash.strftime("%H:%M")

if _wd_dash:
    _cur_d = _wd_dash["current"]
    _wtemp_d = round(_cur_d["temperature_2m"])
    _wcode_d = int(_cur_d["weathercode"])
    _humid_d = round(_cur_d.get("relative_humidity_2m", 0))
    _vento_d = round(_cur_d.get("wind_speed_10m", 0))
    _c = _wcode_d
    if _c == 0:                      _wemoji_d, _wdesc_d = "☀️", "Céu limpo"
    elif _c in (1,2):                _wemoji_d, _wdesc_d = "🌤️", "Poucas nuvens"
    elif _c == 3:                    _wemoji_d, _wdesc_d = "☁️", "Nublado"
    elif _c in (45,48):              _wemoji_d, _wdesc_d = "🌫️", "Névoa"
    elif _c in (51,53,55):           _wemoji_d, _wdesc_d = "🌦️", "Chuvisco"
    elif _c in (61,63,65,80,81,82):  _wemoji_d, _wdesc_d = "🌧️", "Chuva"
    elif _c in (95,96,99):           _wemoji_d, _wdesc_d = "⛈️", "Tempestade"
    elif _c in (71,73,75,77):        _wemoji_d, _wdesc_d = "❄️", "Neve"
    else:                            _wemoji_d, _wdesc_d = "🌡️", ""
    _whtml = f"""<div class="wco" style="text-align:center;background:rgba(28,29,33,0.85);backdrop-filter:blur(8px);">
  <div style="font-size:1.6rem;line-height:1;">{_wemoji_d}</div>
  <div style="font-size:1.3rem;font-weight:700;line-height:1.2;letter-spacing:-0.5px;color:var(--c-text);margin-top:3px;">{_wtemp_d}°</div>
  <div style="font-size:0.6rem;color:var(--c-text-2);margin-top:2px;">{_wdesc_d}</div>
  <div style="font-size:0.55rem;color:var(--c-muted);margin-top:1px;">Quirinópolis</div>
</div>"""
else:
    _whtml = ""

# ── Alertas automáticos (computados aqui, renderizados abaixo da busca) ──────
get_db()  # abre a conexão: é ela que descobre se o Turso está bloqueado
if _turso_estado()["bloqueado"]:
    st.warning(
        "🚧 **Modo somente leitura.** " + _MSG_TURSO_BLOQUEADO
        + " Enquanto isso o app mostra os dados da última sincronização; "
        "uploads, contagens e demais gravações não vão funcionar."
    )

_hoje_alertas = datetime.now(tz=_BRT).date().isoformat()
if (
    "alertas_cache" not in st.session_state  # pop() nos uploads força re-registro
    or st.session_state.get("alertas_reg_date") != _hoje_alertas
):
    # Sessão nova NÃO força: o registro roda no máximo 1x por dia para o app
    # inteiro. Só força quando um upload desta sessão tirou o "alertas_cache".
    _forcar_alertas = (
        "alertas_reg_date" in st.session_state and "alertas_cache" not in st.session_state
    )
    if _registrar_alertas_1x_dia(forcar=_forcar_alertas):
        _ler_alertas_para_exibir.clear()  # invalida cache de leitura após escrita
    st.session_state["alertas_reg_date"] = _hoje_alertas
    st.session_state["alertas_cache"] = True  # sentinela para que os pop() nos uploads continuem funcionando

_alertas = _ler_alertas_para_exibir()
_al_val    = _alertas.get("validade_30d", [])
_al_pend   = _alertas.get("pendencia_5d", [])
_al_reconc = _alertas.get("reconciliacao_gv", [])
_al_aumento = _alertas.get("aumento_estoque", [])
_al_transf = _alertas.get("transferencia_saida", [])

# ── Separação de estocados pendente ──────────────────────────────────────────
_GRUPOS_EQUIP = (
    "MAQUINARIOS E FERRAMENTAS",
    "EQUIPAMENTOS DE INFORMATICA",
    "MAQUINAS E IMPLEMENTOS AGRICOLAS",
)
try:
    _df_mat_home = get_materiais_terceiros(grupos_excluir=_GRUPOS_EQUIP)
    _al_sep_pendentes = cooperados_com_itens_pendentes(
        _df_mat_home, get_materiais_separacao_itens()
    )
except Exception:
    _al_sep_pendentes = []

# ── Retiradas de cooperados detectadas nas últimas 24h ───────────────────────
# O aviso some sozinho 1 dia depois da importação que o gerou.
try:
    _al_retiradas = get_retiradas_recentes(24)
except Exception:
    _al_retiradas = []

stock_count = get_stock_count()
has_mestre = stock_count > 0

# ── Header CAMDA compacto (sticky, só no dashboard, após autenticação) ──────
def apply_header_css() -> None:
    """CSS do header compacto e da busca integrada — bloco único.

    Todo o CSS novo do topo fica centralizado aqui para não espalhar
    st.markdown pelo código.
    """
    st.markdown("""
<style>
:root {
    /* Topbar herda os tokens globais (--c-*); nomes --ch-* mantidos
       para não mexer nas regras abaixo. */
    --ch-grad-a: var(--c-bg);
    --ch-grad-b: var(--c-bg);
    --ch-border: var(--c-line);
    --ch-text: var(--c-text);
    --ch-muted: var(--c-muted);
    --ch-cyan: var(--c-text);
    --ch-cyan-soft: var(--c-text-2);
    --ch-green: var(--c-ok);
    --ch-red: var(--c-crit);
}
/* Injetores invisíveis (iframes utilitários colapsados e blocos só-CSS)
   ainda geram um gap de 1rem cada no flex principal, empurrando o header
   para baixo. display:none remove o item do flex e elimina o gap.
   (style:only-child preserva blocos que misturam <style> + conteúdo real.) */
div[data-testid="stElementContainer"]:has(iframe[data-camda-collapse]),
div[data-testid="stElementContainer"]:has(div[data-testid="stMarkdownContainer"] > style:only-child) {
    display: none !important;
}
/* Container Streamlit do header: sticky no topo do scroll principal */
div[data-testid="stVerticalBlock"] > div[data-testid="stElementContainer"]:has(.camda-topbar) {
    position: -webkit-sticky;
    position: sticky !important;
    top: 0;
    z-index: 99;
    margin: 0 !important;
    padding: 0 !important;
}
.camda-topbar {
    height: 54px;
    margin: 0 -0.8rem;   /* full-bleed sobre o padding lateral do block-container */
    padding: 0 18px;
    display: flex;
    align-items: center;
    gap: 16px;
    background: var(--c-bg);
    border-bottom: none;
    color: var(--ch-text);
    font-family: var(--f-sans);
}
/* ── Zona esquerda: marca ── */
.ct-brand { display: flex; align-items: center; gap: 10px; flex: 0 0 auto; }
/* Logo: círculo limão com o "C" preto */
.ct-logo {
    flex: 0 0 auto; width: 36px; height: 36px; border-radius: 50%;
    background: var(--c-accent); color: var(--c-on-accent);
    display: flex; align-items: center; justify-content: center;
    font-family: var(--f-sans); font-weight: 800; font-size: 19px; line-height: 1;
}
.ct-title {
    font-family: var(--f-sans); font-weight: 800; font-size: 16px;
    letter-spacing: 2px; line-height: 1.15; color: var(--ch-text);
}
.ct-sub { font-size: 10.5px; color: var(--ch-muted); line-height: 1.2; letter-spacing: .3px; }
/* ── Zona central: espaço onde o st.text_input real é sobreposto ── */
.ct-mid { flex: 1 1 auto; min-width: 40px; }
/* ── Zona direita: resumo operacional ── */
.ct-ops { display: flex; align-items: center; gap: 14px; flex: 0 0 auto; margin-left: auto; }
.ct-nums { display: flex; align-items: baseline; gap: 14px; }
.ct-num { display: inline-flex; align-items: baseline; }
.ct-num-val {
    font-family: var(--f-sans); font-weight: 700;
    font-size: 14px; color: var(--ch-text); font-variant-numeric: tabular-nums;
}
.ct-num-lbl {
    font-family: var(--f-sans); font-weight: 600;
    font-size: 9.5px; color: var(--c-label); margin-left: 5px;
    letter-spacing: .08em; text-transform: uppercase;
}
/* Contador de divergências do dia: pílula limão, texto preto */
.ct-num.ct-pill {
    background: var(--c-ink); border-radius: var(--r-pill);
    padding: 5px 12px; align-items: center;
}
.ct-num.ct-pill .ct-num-val, .ct-num.ct-pill .ct-num-lbl { color: var(--c-on-ink); }
.ct-num.ct-pill .ct-num-lbl { opacity: .8; }
.ct-sep { width: 1px; height: 26px; background: var(--ch-border); flex: 0 0 auto; }
.ct-fil { display: flex; flex-direction: column; gap: 2px; }
.ct-fil-name { font-size: 11px; font-weight: 600; letter-spacing: 1px; color: var(--c-text-2); }
/* ── Responsivo ── */
@media (max-width: 720px) {
    .camda-topbar { gap: 10px; padding: 0 12px; }
    /* fica só o essencial: marca e números */
    .ct-sub, .ct-num:not(.ct-pill) .ct-num-lbl, .ct-fil-name, .ct-sep { display: none; }
    .ct-num.ct-pill { padding: 4px 10px; }
    .ct-title { letter-spacing: 2px; font-size: 15px; }
    .ct-nums { gap: 8px; }
    .ct-ops { gap: 8px; }
}
@media (max-width: 640px) {
    .camda-topbar { margin: 0 -0.3rem; }  /* block-container usa 0.3rem no mobile */
}
/* ── Busca integrada: o st.text_input real (key=search_mestre) é puxado
      para cima e fica sticky junto com o header, sobre a zona central.
      Nada de input HTML fake — o widget continua sendo o do Streamlit. ── */
div[data-testid="stVerticalBlock"] > div.st-key-search_mestre {
    position: -webkit-sticky;
    position: sticky !important;
    top: 0;
    z-index: 100;                    /* acima do header, abaixo de popovers/modais */
    height: 54px;
    /* No 1.59 o box do markdown do header mede 1rem a menos que o visual
       (38px) e o gap do flex principal é 1rem: posição normal da busca =
       38 + 16 = 54px abaixo do topo do header → -54px a sobrepõe exata. */
    margin-top: -54px !important;
    margin-bottom: 0 !important;
    display: flex;
    align-items: center;
    justify-content: center;
    /* Reserva as zonas laterais do header: marca à esquerda (~200px) e
       resumo operacional à direita (~410px com filial visível). O input é
       centralizado apenas na zona central restante — antes era centralizado
       na viewport inteira e cobria o "DIVERG. HOJE" em telas médias. */
    box-sizing: border-box;
    padding-left: 200px;
    padding-right: 410px;
    pointer-events: none;            /* só o input captura cliques */
}
div.st-key-search_mestre [data-testid="stTextInput"] {
    width: 100%;
    max-width: 460px;
    min-width: 0;
    pointer-events: auto;
}
/* Busca em pílula escura (#1C1D21) com lupa à esquerda
   (1.59 usa react-aria: stTextInputRootElement é o wrapper com a borda) */
div.st-key-search_mestre [data-testid="stTextInputRootElement"],
div.st-key-search_mestre [data-testid="stTextInput"] [data-baseweb="input"] {
    background-color: var(--c-surface) !important;
    border: 1px solid transparent !important;
    border-radius: var(--r-pill) !important;
    box-shadow: 0 1px 2px rgba(0,0,0,0.04);
    transition: border-color .15s ease, box-shadow .15s ease;
    background-image: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='15' height='15' viewBox='0 0 24 24' fill='none' stroke='%238E9096' stroke-width='2' stroke-linecap='round'%3E%3Ccircle cx='11' cy='11' r='7'/%3E%3Cline x1='21' y1='21' x2='16.2' y2='16.2'/%3E%3C/svg%3E") !important;
    background-repeat: no-repeat !important;
    background-position: 11px center !important;
}
div.st-key-search_mestre .react-aria-TextField,
div.st-key-search_mestre [data-baseweb="base-input"] {
    background: transparent !important;
    border: none !important;
}
div.st-key-search_mestre [data-testid="stTextInput"] input {
    background: transparent !important;
    border: none !important;
    color: var(--ch-text) !important;
    font-family: var(--f-sans) !important;
    font-size: 0.875rem !important;
    padding: 9px 14px 9px 36px !important;
    caret-color: var(--ch-cyan) !important;
}
div.st-key-search_mestre [data-testid="stTextInput"] input::placeholder {
    color: var(--ch-muted) !important;
    opacity: .8 !important;
}
div.st-key-search_mestre [data-testid="stTextInputRootElement"]:focus-within,
div.st-key-search_mestre [data-testid="stTextInput"] [data-baseweb="input"]:focus-within {
    border-color: var(--c-text) !important;
    box-shadow: 0 0 0 3px rgba(215,240,0,0.18) !important;
}
/* Neutraliza o glow verde global (.stTextInput input:focus) apenas na busca */
div.st-key-search_mestre [data-testid="stTextInput"] input:focus {
    border: none !important;
    box-shadow: none !important;
    outline: none !important;
}
/* Telas médias: sem espaço para o nome da filial ao lado da busca */
@media (max-width: 980px) {
    .ct-fil-name, .ct-sep { display: none; }
    div[data-testid="stVerticalBlock"] > div.st-key-search_mestre {
        padding-right: 260px;   /* ops sem filial: itens + pílula de divergências */
    }
}
@media (max-width: 720px) {
    div[data-testid="stVerticalBlock"] > div.st-key-search_mestre {
        /* marca só com título (~150px) + números sem labels (~80px) */
        padding-left: 150px;
        padding-right: 80px;
    }
    div.st-key-search_mestre [data-testid="stTextInput"] {
        max-width: 280px;
    }
    /* Só a pílula de divergências fica à direita: reserva o espaço dela */
    .ct-num:not(.ct-pill) { display: none; }
    div[data-testid="stVerticalBlock"] > div.st-key-search_mestre {
        padding-right: 140px;
    }
}
@media (max-width: 480px) {
    /* Celular: marca só com o logo, sobra largura para a busca */
    .ct-brand > div:not(.ct-logo) { display: none; }
    div[data-testid="stVerticalBlock"] > div.st-key-search_mestre {
        padding-left: 58px;
        padding-right: 136px;
    }
}
</style>
""", unsafe_allow_html=True)


def render_camda_header(total_itens=None, n_diverg_dia=None) -> None:
    """Renderiza o header compacto de 54px (marca · busca · resumo operacional)."""
    total_txt = f"{total_itens:,}".replace(",", ".") if isinstance(total_itens, int) else "—"
    div_txt = str(n_diverg_dia) if isinstance(n_diverg_dia, int) else "—"
    st.markdown(f"""
<div class="camda-topbar">
  <div class="ct-brand">
    <div class="ct-logo" aria-hidden="true">C</div>
    <div>
      <div class="ct-title">CAMDA</div>
      <div class="ct-sub">Controle de Estoque</div>
    </div>
  </div>
  <div class="ct-mid"></div>
  <div class="ct-ops">
    <div class="ct-nums">
      <span class="ct-num"><span class="ct-num-val">{total_txt}</span><span class="ct-num-lbl">itens</span></span>
      <span class="ct-num ct-pill"><span class="ct-num-val">{div_txt}</span><span class="ct-num-lbl">diverg. hoje</span></span>
    </div>
    <div class="ct-sep"></div>
    <div class="ct-fil">
      <div class="ct-fil-name">FILIAL 01053 · QUIRINÓPOLIS</div>
    </div>
  </div>
</div>
""", unsafe_allow_html=True)


apply_header_css()

# ── Dados dinâmicos do header ────────────────────────────────────────────────
# Divergências registradas hoje (criado_em = '%Y-%m-%d %H:%M:%S' em BRT)
_df_divs_hdr = get_divergencias()
_hoje_iso_hdr = datetime.now(tz=_BRT).strftime("%Y-%m-%d")
try:
    _n_diverg_hoje = (
        int(_df_divs_hdr["criado_em"].astype(str).str.startswith(_hoje_iso_hdr).sum())
        if not _df_divs_hdr.empty else 0
    )
except Exception:
    _n_diverg_hoje = 0

render_camda_header(stock_count, _n_diverg_hoje)

# ── Dashboard ────────────────────────────────────────────────────────────────
if has_mestre:
    df_mestre = get_current_stock()
    df_pa = get_principios_ativos()

    # Combina dados de P.A. do banco com o catálogo Excel (mesma lógica da aba 🧬)
    _mapa_excel_search = carregar_mapa_produtos_camda()
    _mapa_db_search: dict = {}
    for _, _r in df_pa.iterrows():
        _mapa_db_search[str(_r["produto"]).strip().upper()] = str(_r["principio_ativo"]).strip()
    _mapa_pa_search = {**_mapa_excel_search, **_mapa_db_search}
    has_pa = bool(_mapa_pa_search)

    _agora_hdr = datetime.now(tz=_BRT)
    _meta_data = _agora_hdr.strftime("%d/%m/%Y · %H:%M")
    search_placeholder = "Nome, código ou princípio ativo..." if has_pa else "Nome ou código..."
    search_term = st.text_input("🔍 Buscar no Mestre", placeholder=search_placeholder, label_visibility="collapsed", key="search_mestre")
    import iframe_compat as _stc_ac
    _stc_ac.html("""<script>
    (function() {
        // Colapsa o próprio iframe e até 3 containers pai imediatos
        try {
            var _feAc = window.frameElement;
            if (_feAc) {
                _feAc.style.cssText = 'display:none!important;height:0!important;width:0!important;border:none!important;position:absolute!important;';
                var _pAc = _feAc.parentElement;
                var _STOPAc = /stVerticalBlock|stMain|stApp|block-container|stAppView/;
                for (var _iAc = 0; _iAc < 3; _iAc++) {
                    if (!_pAc || _pAc === document.body) break;
                    var _tidAc = (_pAc.getAttribute && _pAc.getAttribute('data-testid')) || '';
                    var _clsAc = _pAc.className || '';
                    if (_STOPAc.test(_tidAc) || _STOPAc.test(_clsAc)) break;
                    _pAc.style.height = '0';
                    _pAc.style.minHeight = '0';
                    _pAc.style.margin = '0';
                    _pAc.style.padding = '0';
                    _pAc.style.overflow = 'hidden';
                    _pAc.style.lineHeight = '0';
                    _pAc = _pAc.parentElement;
                }
            }
        } catch(_eAc) {}
        var d = window.parent.document;

        // Injeta CSS persistente no <head> com MutationObserver p/ sobreviver re-renders
        if (!d.getElementById('camda-fix-padding')) {
            var s = d.createElement('style');
            s.id = 'camda-fix-padding';
            s.textContent = [
                'header[data-testid="stHeader"]{display:none!important;height:0!important;min-height:0!important;}',
                '[data-testid="stDecoration"]{display:none!important;height:0!important;min-height:0!important;overflow:hidden!important;}',
                'div[data-testid="stToolbar"]{display:none!important;}',
                'section[data-testid="stMain"]{padding-top:0!important;margin-top:0!important;}',
                'div[data-testid="stMainBlockContainer"]{padding-top:0!important;margin-top:0!important;}',
                '.block-container{padding-top:0!important;}',
                'div[data-testid="stAppViewBlockContainer"]{padding-top:0!important;margin-top:0!important;}'
            ].join('');
            d.head.appendChild(s);
        }
        // Força remoção direta dos elementos de decoração via DOM
        function hideDecoration() {
            try {
                var deco = d.querySelector('[data-testid="stDecoration"]');
                if (deco) { deco.style.cssText = 'display:none!important;height:0!important;'; }
                var hdr = d.querySelector('header[data-testid="stHeader"]');
                if (hdr) { hdr.style.cssText = 'display:none!important;height:0!important;'; }
            } catch(e) {}
        }
        hideDecoration();
        setTimeout(hideDecoration, 300);
        setTimeout(hideDecoration, 800);
        // MutationObserver para zerar padding sempre que o Streamlit o reaplica
        try {
            var obs = new MutationObserver(function() {
                var main = d.querySelector('section[data-testid="stMain"]');
                if (main && main.style.paddingTop !== '0px') main.style.paddingTop = '0px';
                var mbc = d.querySelector('div[data-testid="stMainBlockContainer"]');
                if (mbc && mbc.style.paddingTop !== '0px') mbc.style.paddingTop = '0px';
                var bc = d.querySelector('.block-container');
                if (bc && bc.style.paddingTop !== '0px') bc.style.paddingTop = '0px';
            });
            obs.observe(d.body, {attributes: true, subtree: true, attributeFilter: ['style']});
        } catch(e) {}

        function disableAutocomplete() {
            try {
                var inputs = d.querySelectorAll('input[type="text"], input:not([type])');
                inputs.forEach(function(el) {
                    el.setAttribute('autocomplete', 'new-password');
                    el.setAttribute('readonly', '');
                    setTimeout(function(){ el.removeAttribute('readonly'); }, 50);
                });
            } catch(e) {}
        }
        setTimeout(disableAutocomplete, 200);
        setTimeout(disableAutocomplete, 800);
    })();
    </script>""", height=0)

    # ── Alertas (abaixo da busca, compacto) ──────────────────────────────────
    if (_al_val or _al_pend or _al_reconc or _al_aumento or _al_transf
            or _al_sep_pendentes or _al_retiradas):
        _pills = []

        def _al_item(_ic, _cls, _titulo, _detalhe=""):
            """Linha do card de avisos: ícone em círculo colorido, título em
            negrito e detalhe em cinza embaixo."""
            _det = f'<div class="al-det">{_detalhe}</div>' if _detalhe else ""
            return (
                f'<div class="al-row {_cls}"><div class="al-ic">{_ic}</div>'
                f'<div class="al-txt"><div class="al-tit">{_titulo}</div>{_det}</div></div>'
            )

        if _al_retiradas:
            _n_coop_ret = len(_al_retiradas)
            _tot_ret = sum(a["qtd"] for a in _al_retiradas)
            _tot_ret_txt = (
                f"{_tot_ret:,.0f}" if abs(_tot_ret - round(_tot_ret)) <= 0.001
                else f"{_tot_ret:,.2f}"
            ).replace(",", "X").replace(".", ",").replace("X", ".")
            if _n_coop_ret == 1:
                _a_ret = _al_retiradas[0]
                _n_prod_ret = _a_ret["produtos"]
                _tit_ret = f'Retirada de estocado — {_a_ret["cooperado"]}'
                _det_ret = (
                    f'{_tot_ret_txt} un. em {_n_prod_ret} produto'
                    f'{"s" if _n_prod_ret > 1 else ""}'
                )
            else:
                _nomes_ret = ", ".join(
                    f'{a["cooperado"]} ({a["qtd"]:,.0f} un.)'.replace(",", ".")
                    for a in _al_retiradas[:3]
                )
                if _n_coop_ret > 3:
                    _nomes_ret += f" +{_n_coop_ret - 3}"
                _tit_ret = (
                    f'Retirada de estocado — {_n_coop_ret} cooperados '
                    f'({_tot_ret_txt} un.)'
                )
                _det_ret = _nomes_ret
            _pills.append(_al_item("📤", "al-retirada", _tit_ret, _det_ret))
        if _al_sep_pendentes:
            _n_sep = len(_al_sep_pendentes)
            _pills.append(_al_item(
                "📦", "al-sep",
                f'{_n_sep} cliente{"s" if _n_sep > 1 else ""} com produtos para separar',
                "Separação de estocados pendente",
            ))
        if _al_pend:
            n = len(_al_pend)
            _pills.append(_al_item(
                "⏳", "al-pend", f'{n} pendência{"s" if n > 1 else ""}',
                "Sem entrega há mais de 5 dias",
            ))
        if _al_val:
            _urgentes = [a for a in _al_val if a["dias_restantes"] <= 7]
            _normais  = [a for a in _al_val if a["dias_restantes"] > 7]
            if _urgentes:
                _nomes = ", ".join(dict.fromkeys(a["produto"] for a in _urgentes[:3]))
                if len(_urgentes) > 3:
                    _nomes += f" +{len(_urgentes) - 3}"
                _pills.append(_al_item(
                    "⏰", "al-urgente",
                    f'{len(_urgentes)} lote{"s" if len(_urgentes) > 1 else ""} vencendo em ≤7 dias',
                    _nomes,
                ))
            if _normais:
                _pills.append(_al_item(
                    "📅", "al-aviso",
                    f'{len(_normais)} lote{"s" if len(_normais) > 1 else ""} vence em até 30 dias',
                    "Confira a aba Validade",
                ))
        if _al_reconc:
            # Separa alertas de "possível faturamento" dos de divergência GV
            _al_poss_fat = [a for a in _al_reconc if a.get("status") == "possivel_faturamento"]
            _al_gv_div   = [a for a in _al_reconc if a.get("origem") == "gv"]
            if _al_poss_fat:
                _nomes_pf = ", ".join(a["cooperado"] for a in _al_poss_fat[:4])
                if len(_al_poss_fat) > 4:
                    _nomes_pf += f" +{len(_al_poss_fat) - 4}"
                _pills.append(_al_item("🧾", "al-gv", "Possível faturamento", _nomes_pf))
            if _al_gv_div:
                _n_gv = len(_al_gv_div)
                _nomes_gv = ", ".join(a["cooperado"] for a in _al_gv_div[:3])
                if _n_gv > 3:
                    _nomes_gv += f" +{_n_gv - 3}"
                _pills.append(_al_item(
                    "🔎", "al-gv",
                    f'Divergência GV — {_n_gv} cooperado{"s" if _n_gv > 1 else ""}',
                    _nomes_gv,
                ))
        if _al_aumento:
            _nomes_au = ", ".join(
                f"{a['produto']} +{a['delta']}" for a in _al_aumento
            )
            _pills.append(_al_item("📈", "al-aumento", "Aumento de estoque", _nomes_au))
        if _al_transf:
            _nomes_tr = ", ".join(
                f"{a['produto']} {a['delta']}" for a in _al_transf
            )
            _pills.append(_al_item("🔄", "al-transferencia", "Possível transferência", _nomes_tr))
        st.markdown(
            """
            <style>
            .al-wrap{background:var(--c-surface);border-radius:var(--r-card);padding:6px;
                margin:6px 0 10px 0;display:flex;flex-direction:column;gap:2px;}
            .al-row{display:flex;align-items:center;gap:12px;padding:8px 10px;border-radius:14px;}
            .al-row + .al-row{border-top:1px solid var(--c-line);border-radius:0 0 14px 14px;}
            .al-ic{flex:0 0 36px;width:36px;height:36px;border-radius:50%;display:flex;
                align-items:center;justify-content:center;font-size:1rem;background:var(--c-info-soft);}
            .al-txt{min-width:0;font-family:var(--f-sans);line-height:1.3;}
            .al-tit{font-weight:700;font-size:0.84rem;color:var(--c-text);}
            .al-det{font-size:0.76rem;color:var(--c-muted);margin-top:1px;
                overflow-wrap:anywhere;}
            .al-retirada .al-ic{background:var(--c-crit-soft);}
            .al-pend .al-ic{background:var(--c-crit-soft);}
            .al-sep .al-ic, .al-urgente .al-ic, .al-aviso .al-ic{background:var(--c-warn-soft);}
            .al-aumento .al-ic{background:var(--c-ok-soft);}
            .al-gv .al-ic{background:var(--c-info-soft);}
            .al-transferencia .al-ic{background:var(--c-purple-soft);}
            @media (min-width: 900px){
                .al-wrap{display:grid;grid-template-columns:repeat(auto-fit,minmax(280px,1fr));gap:2px 8px;}
                .al-row + .al-row{border-top:none;border-radius:14px;}
            }
            </style>
            """ + f'<div class="al-wrap">{"".join(_pills)}</div>',
            unsafe_allow_html=True,
        )

    df_view = df_mestre
    pa_match_info = ""
    if search_term:
        _st_lower = search_term.strip().lower()
        # ── Palavras-chave de status ──────────────────────────────────────────
        if _st_lower in ("falta", "faltando"):
            _df_divs_f = get_divergencias()
            _div_codes_falta = set(_df_divs_f[_df_divs_f["status"] == "falta"]["codigo"].tolist()) if not _df_divs_f.empty else set()
            df_view = df_view[(df_view["status"] == "falta") | (df_view["codigo"].isin(_div_codes_falta))]
            st.caption(f"🔴 **{len(df_view)}** produto(s) faltando")
        elif _st_lower in ("sobra", "sobrando"):
            _df_divs_s = get_divergencias()
            _div_codes_sobra = set(_df_divs_s[_df_divs_s["status"] == "sobra"]["codigo"].tolist()) if not _df_divs_s.empty else set()
            df_view = df_view[(df_view["status"] == "sobra") | (df_view["codigo"].isin(_div_codes_sobra))]
            st.caption(f"🟡 **{len(df_view)}** produto(s) sobrando")
        elif _st_lower in ("avaria", "avarias"):
            _df_av_k = listar_avarias(apenas_abertas=True)
            _cod_av = set(_df_av_k["codigo"].tolist()) if not _df_av_k.empty else set()
            df_view = df_view[df_view["codigo"].isin(_cod_av)]
            st.caption(f"🔴 **{len(df_view)}** produto(s) com avaria em aberto")
        else:
            # Busca padrão por nome/código (contém), excluindo registros AUTO_
            # AUTO_ são artefatos de import mal-parseado e não devem poluir a busca
            mask_nome_cod = (
                df_view["produto"].str.contains(search_term, case=False, na=False, regex=False)
                | df_view["codigo"].str.contains(search_term, case=False, na=False, regex=False)
            ) & ~df_view["codigo"].str.startswith("AUTO_")

            # Busca por princípio ativo usando o mesmo match multi-etapa da aba 🧬
            mask_pa = pd.Series([False] * len(df_view), index=df_view.index)
            if has_pa:
                _idx_search = _build_pa_lookup(_mapa_pa_search)
                _term_up = search_term.upper()
                mask_pa = df_view["produto"].apply(
                    lambda x: _term_up in _lookup_pa_from_index(str(x), *_idx_search).upper()
                )

            mask = mask_nome_cod | mask_pa
            n_pa = int((mask_pa & ~mask_nome_cod).sum())
            if n_pa > 0 and not mask_nome_cod.any():
                # Busca encontrou apenas por P.A. — mostrar qual P.A. foi encontrado
                pa_found = sorted({
                    _lookup_pa_from_index(str(x), *_idx_search)
                    for x in df_view.loc[mask_pa, "produto"]
                    if _term_up in _lookup_pa_from_index(str(x), *_idx_search).upper()
                })
                pa_match_info = f"🧬 Princípio ativo: **{', '.join(pa_found[:3])}** → {n_pa} produto(s)"
            elif n_pa > 0:
                pa_match_info = f"🧬 Inclui {n_pa} produto(s) por princípio ativo"

            df_view = df_view[mask]

            if pa_match_info:
                st.caption(pa_match_info)

    n_ok = (df_view["status"] == "ok").sum()
    _df_divs = get_divergencias()
    n_falta = int((_df_divs["status"] == "falta").sum()) if not _df_divs.empty else 0
    n_sobra = int((_df_divs["status"] == "sobra").sum()) if not _df_divs.empty else 0

    df_reposicao = get_reposicao_pendente()
    n_repor = len(df_reposicao)
    n_avarias = get_avarias_count_abertas()

    st.markdown(f"""
    <div class="stat-row">
        <div class="stat-card stat-hero"><span class="stat-hero-ic"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 8l-9-5-9 5 9 5 9-5z"/><path d="M3 8v8l9 5 9-5V8"/><path d="M12 13v8"/></svg></span><span class="stat-hero-arrow"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M7 17L17 7"/><path d="M8 7h9v9"/></svg></span><div class="stat-value">{len(df_view)}</div><div class="stat-label">Total</div></div>
        <div class="stat-card"><div class="stat-value green">{n_ok}</div><div class="stat-label">OK</div></div>
        <div class="stat-card"><div class="stat-value red">{n_falta}</div><div class="stat-label">Faltas</div></div>
        <div class="stat-card"><div class="stat-value amber">{n_sobra}</div><div class="stat-label">Sobras</div></div>
        <div class="stat-card"><div class="stat-value blue">{n_repor}</div><div class="stat-label">Repor Loja</div></div>
        <div class="stat-card"><div class="stat-value red">{n_avarias}</div><div class="stat-label">Avarias</div></div>
    </div>
    """, unsafe_allow_html=True)

    pendentes_pa = get_produtos_sem_principio_ativo()
    n_pendentes = len(pendentes_pa)

    _n_entradas_pending = len(_al_aumento)

    # ── Navegação do dashboard: renderização preguiçosa (lazy) ──────────────
    # Antes usava st.tabs(), que renderiza o corpo das 19 abas em TODO rerun:
    # a entrada no dashboard só terminava depois de computar e montar o DOM
    # de todas as abas, e cada interação repetia esse custo. Com st.pills +
    # renderização condicional, apenas a aba ativa é executada — a entrada e
    # a troca de aba custam 1/19 do trabalho anterior.
    # Labels ficam estáticas (sem contadores) para não invalidar o widget.
    _DASH_TABS = [
        "📊 Info", "🗺️ Mapa Estoque", "⚠️ Divergências", "🏪 Repor na Loja",
        "📈 Vendas", "📉 Cobertura", "📌 Mural", "🗓️ Última Venda",
        "📦 Pendências", "🔴 Avarias", "📅 Agenda", "📋 Contagem",
        "📅 Validade", "📊 Histórico", "🧬 P. Ativos", "📦 Estocados",
        "🔄 Inv. Cíclico", "📋 Hist. Contagem", "📥📤 Movimentações",
        "🏷️ Etiquetas",
    ]
    (_TAB_INFO, _TAB_MAPA, _TAB_DIVERG, _TAB_REPOR, _TAB_VENDAS,
     _TAB_COBERTURA, _TAB_MURAL, _TAB_ULT_VENDA, _TAB_PENDENCIAS,
     _TAB_AVARIAS, _TAB_AGENDA, _TAB_CONTAGEM, _TAB_VALIDADE,
     _TAB_HISTORICO, _TAB_PATIVOS, _TAB_ESTOCADOS, _TAB_CICLICO,
     _TAB_HIST_CONTAGEM, _TAB_ENTRADAS, _TAB_ETIQUETAS) = _DASH_TABS

    # st.pills permite "desmarcar" a pill ativa (retorna None); restaura a
    # última aba escolhida antes de instanciar o widget para nunca ficar
    # sem aba selecionada.
    if st.session_state.get("dash_nav") is None:
        st.session_state["dash_nav"] = st.session_state.get("_dash_nav_last", _TAB_INFO)
    _dash_tab = st.pills(
        "Navegação do dashboard", _DASH_TABS, selection_mode="single",
        key="dash_nav", label_visibility="collapsed",
    )
    if _dash_tab is None:
        _dash_tab = st.session_state.get("_dash_nav_last", _TAB_INFO)
    st.session_state["_dash_nav_last"] = _dash_tab

    if _dash_tab == _TAB_INFO:
        # ── Dados ──────────────────────────────────────────────────────────
        _df_d = get_divergencias()
        _df_falta_i = _df_d[_df_d["status"] == "falta"] if not _df_d.empty else pd.DataFrame(columns=["id","codigo","produto","categoria","delta","status","cooperado","criado_em","qtd_sistema"])
        _df_sobra_i = _df_d[_df_d["status"] == "sobra"] if not _df_d.empty else pd.DataFrame(columns=["id","codigo","produto","categoria","delta","status","cooperado","criado_em","qtd_sistema"])

        _df_val_i = get_validade_lotes()
        _hoje_i = datetime.now(tz=_BRT).date()
        _lim30_i = _hoje_i + timedelta(days=30)
        if not _df_val_i.empty and "VENCIMENTO" in _df_val_i.columns:
            _df_venc_i = _df_val_i[
                _df_val_i["VENCIMENTO"].notna() &
                (_df_val_i["VENCIMENTO"].dt.date >= _hoje_i) &
                (_df_val_i["VENCIMENTO"].dt.date <= _lim30_i)
            ].sort_values("VENCIMENTO").copy()
        else:
            _df_venc_i = pd.DataFrame()

        _df_par_i = get_produtos_parados(dias_min=90)
        if _df_par_i is None:
            _df_par_i = pd.DataFrame()

        try:
            _crit_rows_i = get_db().execute(
                "SELECT codigo, produto, categoria, qtd_sistema FROM estoque_mestre "
                "WHERE qtd_sistema > 0 AND qtd_sistema <= 10 ORDER BY qtd_sistema ASC LIMIT 100"
            ).fetchall()
            _df_crit_i = pd.DataFrame(_crit_rows_i, columns=["codigo", "produto", "categoria", "qtd"])
        except Exception as _e_db:
            _avisar_erro_banco('estoque crítico', _e_db)
            _df_crit_i = pd.DataFrame()

        _df_esq_i = get_esquecidos_com_validade(dias_min=90)
        if _df_esq_i is None:
            _df_esq_i = pd.DataFrame()

        _df_cob_i = get_cobertura_estoque()
        _n_ruptura_i = int((_df_cob_i["faixa"] == "RUPTURA").sum()) if not _df_cob_i.empty else 0
        _n_morto_i = int((_df_cob_i["faixa"] == "MORTO").sum()) if not _df_cob_i.empty else 0

        # ── Cards resumo ────────────────────────────────────────────────────
        st.markdown(f"""
        <div class="stat-row">
          <div class="stat-card"><div class="stat-value-lg red">{len(_df_falta_i)}</div><div class="stat-label">Faltando</div></div>
          <div class="stat-card"><div class="stat-value-lg amber">{len(_df_sobra_i)}</div><div class="stat-label">Sobrando</div></div>
          <div class="stat-card"><div class="stat-value-lg amber">{len(_df_venc_i)}</div><div class="stat-label">Vencendo 30d</div></div>
          <div class="stat-card"><div class="stat-value-lg" style="color:var(--c-muted)">{_n_morto_i}</div><div class="stat-label">Morto</div></div>
          <div class="stat-card"><div class="stat-value-lg red">{_n_ruptura_i}</div><div class="stat-label">Ruptura</div></div>
        </div>
        """, unsafe_allow_html=True)

        # ── Falta & Sobra ────────────────────────────────────────────────────
        # Bolinha de status (CSS ::before) no lugar do emoji: metade falta, metade sobra
        st.markdown("""<style>
.st-key-info_falta_sobra summary [data-testid="stMarkdownContainer"] p::before{
    content:"";display:inline-block;width:10px;height:10px;border-radius:50%;
    margin-right:8px;vertical-align:middle;
    background:linear-gradient(90deg,var(--c-crit) 50%,var(--c-warn) 50%);}
.fs-tit{display:flex;align-items:center;gap:8px;font-weight:700;color:var(--c-text);margin:4px 0 8px;}
.fs-dot{width:10px;height:10px;border-radius:50%;flex:0 0 10px;}
</style>""", unsafe_allow_html=True)
        with st.expander(f"Falta & Sobra  —  {len(_df_falta_i)} faltando · {len(_df_sobra_i)} sobrando", expanded=True, key="info_falta_sobra"):
            if _df_falta_i.empty and _df_sobra_i.empty:
                st.caption("✅ Nenhuma divergência registrada.")
            else:
                def _render_grouped(_df, _accent, _border_alpha, _label_sem):
                    if _df.empty:
                        st.caption("Nenhum")
                        return
                    _df_g = _df.copy()
                    _df_g["_coop_raw"] = _df_g["cooperado"].fillna("").astype(str).str.strip()

                    # Agrupa por chave normalizada (sem acento, caixa ou espaços
                    # duplicados): "Serginho" e "SERGINHO" caem no mesmo bloco.
                    def _norm_coop(_s):
                        _s = unicodedata.normalize("NFKD", str(_s))
                        _s = "".join(c for c in _s if not unicodedata.combining(c))
                        return " ".join(_s.split()).casefold()

                    _df_g["_coop_key"] = _df_g["_coop_raw"].map(_norm_coop)
                    # Rótulo exibido = grafia mais frequente de cada chave
                    _rotulo = (
                        _df_g[_df_g["_coop_key"] != ""]
                        .groupby("_coop_key")["_coop_raw"]
                        .agg(lambda s: " ".join(s.mode().iloc[0].split()))
                        .to_dict()
                    )
                    _df_g["_coop_label"] = _df_g["_coop_key"].map(_rotulo).fillna(_label_sem)
                    _ordem = (
                        _df_g.groupby("_coop_label")["delta"].apply(lambda s: s.abs().sum())
                             .sort_values(ascending=False).index.tolist()
                    )
                    for _coop_nome in _ordem:
                        _bloco = _df_g[_df_g["_coop_label"] == _coop_nome]
                        _tot = int(_bloco["delta"].abs().sum())
                        st.markdown(
                            f'<div style="margin:8px 0 4px 0;padding:4px 10px;border-radius:6px;'
                            f'background:var(--c-surface-2);border-left:3px solid {_accent};'
                            f'display:flex;justify-content:space-between;align-items:center;">'
                            f'<span style="color:{_accent};font-weight:700;font-size:0.78rem;'
                            f'text-transform:uppercase;letter-spacing:0.3px;">{_coop_nome}</span>'
                            f'<span style="color:var(--c-label);font-size:0.7rem;">'
                            f'{len(_bloco)} item(ns) · Σ {_tot}</span></div>',
                            unsafe_allow_html=True,
                        )
                        for _, _r in _bloco.iterrows():
                            _delta = int(_r["delta"])
                            st.markdown(
                                f'<div style="background:var(--c-surface-2);border:none;border-left:3px solid {_accent};border-radius:12px;'
                                f'padding:5px 10px;margin-bottom:3px;font-size:0.77rem;display:flex;justify-content:space-between;align-items:center;">'
                                f'<span><span style="color:var(--c-text);font-weight:600;">{_r["produto"]}</span></span>'
                                f'<span style="color:{_accent};font-family:monospace;font-weight:700;font-size:1.1rem;white-space:nowrap;">{_delta:+d}</span>'
                                f'</div>', unsafe_allow_html=True)

                _col_f, _col_s = st.columns(2)
                with _col_f:
                    st.markdown('<div class="fs-tit"><span class="fs-dot" style="background:var(--c-crit);"></span>Faltando</div>', unsafe_allow_html=True)
                    _render_grouped(_df_falta_i, "#FF5A5A", "50", "Sem cooperado")
                with _col_s:
                    st.markdown('<div class="fs-tit"><span class="fs-dot" style="background:var(--c-warn);"></span>Sobrando</div>', unsafe_allow_html=True)
                    _render_grouped(_df_sobra_i, "#FFB020", "50", "Sem cooperado")

        # ── Produtos Vencendo ────────────────────────────────────────────────
        with st.expander(f"📅 Vencendo em 30 dias  —  {len(_df_venc_i)} lote(s)", expanded=True):
            if _df_venc_i.empty:
                st.caption("✅ Nenhum lote vencendo nos próximos 30 dias.")
            else:
                for _, _r in _df_venc_i.head(10).iterrows():
                    _dias_v = (_r["VENCIMENTO"].date() - _hoje_i).days
                    _cor_v = "#FF5A5A" if _dias_v <= 7 else "#FFB020" if _dias_v <= 15 else "#FFB020"
                    st.markdown(
                        f'<div style="background:var(--c-surface-2);border:none;border-left:3px solid {_cor_v};border-radius:12px;'
                        f'padding:5px 10px;margin-bottom:3px;font-size:0.77rem;display:flex;justify-content:space-between;align-items:center;">'
                        f'<span><span style="color:var(--c-text);font-weight:600;">{_r["PRODUTO"]}</span>'
                        f'<br><span style="color:var(--c-muted);font-size:0.67rem;">Lote: {_r["LOTE"]}  ·  {_r["GRUPO"]}</span></span>'
                        f'<span style="color:{_cor_v};font-family:monospace;font-weight:700;font-size:0.9rem;">{_dias_v}d</span>'
                        f'</div>', unsafe_allow_html=True)
                if len(_df_venc_i) > 10:
                    st.caption(f"+ {len(_df_venc_i)-10} lotes — ver aba Validade")

        # ── Produtos Esquecidos ──────────────────────────────────────────────
        with st.expander(f"🌿 Produtos Esquecidos (sem venda 90d+)  —  {len(_df_esq_i)} produto(s)", expanded=False):
            if _df_esq_i.empty:
                st.caption("✅ Nenhum produto esquecido.")
            else:
                for _, _r in _df_esq_i.iterrows():
                    _dp_e = int(_r.get("dias_parado", 0))
                    _uv_e = str(_r.get("ultima_venda_fmt", "Nunca"))
                    _qe_e = int(_r.get("qtd_estoque", 0))
                    _gr_e = str(_r.get("grupo", ""))
                    _dp_e_disp = "Nunca vendido" if _dp_e >= 9999 else f"{_dp_e}d"
                    _cor_e = "#FF5A5A" if _dp_e >= 365 else "#FFB020" if _dp_e >= 180 else "#FFB020"
                    _venc_e = _r.get("vencimento")
                    _venc_str = ""
                    if pd.notna(_venc_e):
                        try:
                            _venc_str = f"  ·  Venc: {pd.Timestamp(_venc_e).strftime('%d/%m/%Y')}"
                        except Exception:
                            pass
                    st.markdown(
                        f'<div style="background:var(--c-surface-2);border:none;border-left:3px solid {_cor_e};border-radius:12px;'
                        f'padding:5px 10px;margin-bottom:3px;font-size:0.77rem;display:flex;justify-content:space-between;align-items:center;">'
                        f'<span><span style="color:var(--c-text);font-weight:600;">{_r["produto"]}</span>'
                        f'<br><span style="color:var(--c-muted);font-size:0.67rem;">{_gr_e}  ·  Última venda: {_uv_e}{_venc_str}</span></span>'
                        f'<span style="color:{_cor_e};font-family:monospace;font-weight:700;font-size:0.85rem;">{_dp_e_disp}&nbsp;|&nbsp;{_qe_e}</span>'
                        f'</div>', unsafe_allow_html=True)

        # ── Produtos Parados ─────────────────────────────────────────────────
        with st.expander(f"⏳ Parados em Estoque (90d+)  —  {len(_df_par_i)} produto(s)", expanded=True):
            if _df_par_i.empty:
                st.caption("✅ Nenhum produto parado.")
            else:
                _n_par = len(_df_par_i)
                if "_parados_offset" not in st.session_state:
                    st.session_state["_parados_offset"] = random.randint(0, max(0, _n_par - 1))
                _offset = st.session_state["_parados_offset"] % _n_par
                _indices = [i % _n_par for i in range(_offset, _offset + min(10, _n_par))]
                _par_sample = _df_par_i.iloc[_indices]
                for _, _r in _par_sample.iterrows():
                    _dp = int(_r.get("dias_parado", 0))
                    _uv = str(_r.get("ultima_venda_fmt", "Nunca"))
                    _qe = int(_r.get("qtd_estoque", 0))
                    st.markdown(
                        f'<div style="background:var(--c-surface-2);border:1px solid var(--c-line-2);border-left:3px solid var(--c-muted);border-radius:12px;'
                        f'padding:5px 10px;margin-bottom:3px;font-size:0.77rem;display:flex;justify-content:space-between;align-items:center;">'
                        f'<span><span style="color:var(--c-text);font-weight:600;">{_r["produto"]}</span>'
                        f'<br><span style="color:var(--c-muted);font-size:0.67rem;">{_r.get("grupo","")}  ·  Última venda: {_uv}</span></span>'
                        f'<span style="color:var(--c-text-2);font-family:monospace;font-weight:700;font-size:0.85rem;">{_dp}d&nbsp;|&nbsp;{_qe}</span>'
                        f'</div>', unsafe_allow_html=True)
                if _n_par > 10:
                    _pc1, _pc2 = st.columns([4, 1])
                    with _pc1:
                        st.caption(f"+ {_n_par - 10} produtos — ver aba Última Venda")
                    with _pc2:
                        if st.button("🔀 Ver outros", key="_btn_parados_next"):
                            st.session_state["_parados_offset"] = (_offset + 10) % _n_par
                            st.rerun()

        # ── Estoque Crítico ──────────────────────────────────────────────────
        with st.expander(f"🚨 Estoque Crítico (≤ 10 un.)  —  {len(_df_crit_i)} produto(s)", expanded=True):
            if _df_crit_i.empty:
                st.caption("✅ Nenhum produto em nível crítico.")
            else:
                for _, _r in _df_crit_i.head(10).iterrows():
                    _qc = int(_r["qtd"])
                    _cor_c = "#FF5A5A" if _qc <= 3 else "#FFB020" if _qc <= 7 else "#7B9BFF"
                    st.markdown(
                        f'<div style="background:var(--c-surface-2);border:1px solid var(--c-line-2);border-left:3px solid {_cor_c};border-radius:12px;'
                        f'padding:5px 10px;margin-bottom:3px;font-size:0.77rem;display:flex;justify-content:space-between;align-items:center;">'
                        f'<span><span style="color:var(--c-text);font-weight:600;">{_r["produto"]}</span>'
                        f'<br><span style="color:var(--c-muted);font-size:0.67rem;">{_r.get("categoria","")}  ·  Cód: {_r["codigo"]}</span></span>'
                        f'<span style="color:{_cor_c};font-family:monospace;font-weight:700;font-size:1rem;">{_qc}</span>'
                        f'</div>', unsafe_allow_html=True)
                if len(_df_crit_i) > 10:
                    st.caption(f"+ {len(_df_crit_i)-10} produtos — ver aba Vendas → Estoque Crítico")

    if _dash_tab == _TAB_MAPA:
        # Monta dict codigo -> qtd_avariada (avarias abertas)
        df_av_mapa = listar_avarias(apenas_abertas=True)
        av_map = df_av_mapa.groupby("codigo")["qtd_avariada"].sum().to_dict() if not df_av_mapa.empty else {}
        # Monta dict codigo -> lista de cooperados com divergência
        df_divs_mapa = get_divergencias()
        divs_map = {}
        if not df_divs_mapa.empty:
            for _, drow in df_divs_mapa.iterrows():
                cod = _codigo_key(drow["codigo"])
                if not cod:
                    continue
                entry = {
                    "cooperado": str(drow["cooperado"]) if drow["cooperado"] else "—",
                    "delta": int(drow["delta"]),
                    "status": str(drow["status"]),
                }
                divs_map.setdefault(cod, []).append(entry)
        # Monta dict produto_upper -> vencimento mais próximo para animação de validade
        _val_map_mapa: dict = {}
        try:
            _val_rows_mapa = get_db().execute(
                "SELECT produto, vencimento FROM validade_lotes"
            ).fetchall()
            for _vr in _val_rows_mapa:
                _vk = str(_vr[0]).strip().upper()
                _vv = str(_vr[1])
                if _vk not in _val_map_mapa or _vv < _val_map_mapa[_vk]:
                    _val_map_mapa[_vk] = _vv
        except Exception:
            pass
        st.markdown(build_css_treemap(df_view, "TODOS", avarias_map=av_map, divergencias_map=divs_map, validade_map=_val_map_mapa, ctx="mapa"), unsafe_allow_html=True)

        # Injeta modal de cooperados via iframe (st.markdown bloqueia <script>)
        import json as _json
        import iframe_compat as _comp
        _divs_json = _json.dumps(divs_map, ensure_ascii=False)
        _comp.html(f"""
<script>
(function() {{
  var doc = window.parent.document;
  var DIVS = {_divs_json};

  // Remove e recria o overlay para garantir dados atualizados
  var old = doc.getElementById('tm-div-overlay');
  if (old) old.remove();

  var overlay = doc.createElement('div');
  overlay.id = 'tm-div-overlay';
  overlay.style.cssText = 'display:none;position:fixed;inset:0;background:rgba(0,0,0,0.45);z-index:99999;align-items:center;justify-content:center;';
  overlay.innerHTML = [
    '<div id="tm-div-modal" style="background:var(--c-surface-2);border:1px solid var(--c-line-2);border-radius:16px;',
    'padding:24px;min-width:320px;max-width:480px;width:90%;',
    'box-shadow:0 20px 60px rgba(0,0,0,0.2);position:relative;">',
      '<button id="tm-div-close" style="position:absolute;top:12px;right:14px;background:none;border:none;',
      'color:var(--c-muted);font-size:1.2rem;cursor:pointer;line-height:1;">&#x2715;</button>',
      '<div style="font-size:0.65rem;color:var(--c-muted);font-family:monospace;letter-spacing:1px;',
      'text-transform:uppercase;margin-bottom:4px;">Divergências</div>',
      '<div id="tm-div-produto" style="font-size:1rem;font-weight:700;color:var(--c-text);margin-bottom:16px;"></div>',
      '<div id="tm-div-body"></div>',
    '</div>'
  ].join('');
  doc.body.appendChild(overlay);

  doc.getElementById('tm-div-close').addEventListener('click', function() {{
    overlay.style.display = 'none';
  }});
  overlay.addEventListener('click', function(ev) {{
    if (ev.target === overlay) overlay.style.display = 'none';
  }});
  doc.addEventListener('keydown', function(ev) {{
    if (ev.key === 'Escape') overlay.style.display = 'none';
  }});

  function esc(s) {{ return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;'); }}
  function normCode(v) {{
    var s = String(v || '').trim().toUpperCase();
    if (/^\\d+\\.0+$/.test(s)) s = s.split('.', 1)[0];
    return s;
  }}

  function openModal(tile) {{
    var cod  = tile.getAttribute('data-codigo');
    var nome = (tile.querySelector('.tm-name') || {{}}).innerText || cod;
    var entries = DIVS[normCode(cod)] || DIVS[cod];
    if (!entries || entries.length === 0) return;
    doc.getElementById('tm-div-produto').innerHTML =
      esc(nome) + ' <span style="font-size:0.65rem;color:var(--c-muted);font-family:monospace;">' + esc(cod) + '</span>';
    var html = '<div style="display:flex;flex-direction:column;gap:8px;">';
    entries.forEach(function(e) {{
      var clr  = e.delta < 0 ? '#FF5A5A' : '#3CCFBF';
      var sign = e.delta < 0 ? '&#9660;' : '&#9650;';
      var lbl  = e.status === 'falta' ? 'Falta' : 'Sobra';
      html += '<div style="background:var(--c-surface-2);border-radius:12px;padding:12px 14px;' +
              'display:flex;align-items:center;justify-content:space-between;gap:12px;">';
      html += '<div><div style="font-size:0.75rem;color:var(--c-text-2);margin-bottom:2px;">Cooperado</div>' +
              '<div style="font-size:0.9rem;font-weight:600;color:var(--c-text);">' + esc(e.cooperado) + '</div></div>';
      html += '<div style="text-align:right;flex-shrink:0;">' +
              '<div style="font-size:0.65rem;color:var(--c-muted);margin-bottom:2px;">' + lbl + '</div>' +
              '<div style="font-size:1rem;font-weight:700;color:' + clr + ';font-family:monospace;">' +
              sign + Math.abs(e.delta) + '</div></div>';
      html += '</div>';
    }});
    html += '</div>';
    doc.getElementById('tm-div-body').innerHTML = html;
    overlay.style.display = 'flex';
  }}

  function _closestTile(el) {{
    if (!el || !el.closest) return null;
    return el.closest('.tm-tile[data-ctx="mapa"][data-codigo]');
  }}

  if (!doc._mapaDivDelegated) {{
    doc._mapaDivDelegated = true;
    doc.addEventListener('click', function(ev) {{
      var tile = _closestTile(ev.target);
      if (!tile) return;
      openModal(tile);
    }}, true);
  }}
}})();
</script>
""", height=0)

    if _dash_tab == _TAB_DIVERG:
        df_div = get_divergencias()
        if df_div.empty:
            st.info("Nenhuma divergência.")
        else:
            # Normaliza case do cooperado para evitar duplicatas por variação de maiúsculas/minúsculas
            if "cooperado" in df_div.columns:
                df_div["cooperado"] = df_div["cooperado"].fillna("").astype(str).str.strip().str.upper()
                df_div["cooperado"] = df_div["cooperado"].replace("", None)

            # ── Gráfico de barras: faltas por cooperado ──────────────────────────
            import json as _json_chart
            # Agrega produtos com mesmo código dentro de cada cooperado
            _chart_groups: dict = {}
            for _, _cr in df_div.iterrows():
                _coop = str(_cr.get("cooperado") or "").strip()
                if not _coop or _coop.upper() == "SEM COOPERADO":
                    _coop = "Sem cooperado"
                _delta = int(_cr["delta"]) if pd.notnull(_cr.get("delta")) else 0
                _sis = int(_cr["qtd_sistema"]) if pd.notnull(_cr.get("qtd_sistema")) else 0
                _cod = str(_cr.get("codigo", ""))
                _coop_dict = _chart_groups.setdefault(_coop, {})
                if _cod not in _coop_dict:
                    _coop_dict[_cod] = {
                        "p": str(_cr.get("produto", "")),
                        "cod": _cod,
                        "cat": str(_cr.get("categoria", "")),
                        "sis": _sis,
                        "diff": _delta,
                    }
                else:
                    _coop_dict[_cod]["diff"] += _delta
                # fis sempre recalculado a partir do sis e diff acumulado
                _coop_dict[_cod]["fis"] = _coop_dict[_cod]["sis"] + _coop_dict[_cod]["diff"]
            _dados_json = _json_chart.dumps(
                [{"coop": _c, "itens": list(_its.values())} for _c, _its in _chart_groups.items()],
                ensure_ascii=False,
            )
            _html_divbar = """<!DOCTYPE html>
<html>
<head><meta charset="utf-8">
<link rel="preconnect" href="https://fonts.googleapis.com">
<link href="https://fonts.googleapis.com/css2?family=IBM+Plex+Sans:wght@400;500;600;700&family=IBM+Plex+Mono:wght@400;500;600;700&display=swap" rel="stylesheet">
<style>
*{box-sizing:border-box;margin:0;padding:0;font-family:'IBM Plex Sans',system-ui,sans-serif;}
body{background:transparent;padding:0;}
.card{background:var(--c-bg);border:0.5px solid rgba(255,255,255,0.08);border-radius:12px;padding:1.25rem 1.5rem 1rem;}
.card-header{display:flex;justify-content:space-between;align-items:flex-start;margin-bottom:0.75rem;}
.card-title{font-size:11px;font-weight:500;letter-spacing:0.08em;color:var(--c-muted);margin:0 0 4px;text-transform:uppercase;}
.card-subtitle{font-size:13px;color:var(--c-text-2);margin:0;opacity:0.7;}
.legend{display:flex;gap:14px;font-size:12px;color:var(--c-text-2);flex-shrink:0;}
.legend span{display:flex;align-items:center;gap:6px;}
.ldot{width:8px;height:8px;border-radius:2px;display:inline-block;}
.panel-overlay{display:none;position:fixed;inset:0;background:rgba(0,0,0,0.6);z-index:50;align-items:center;justify-content:center;}
.panel-overlay.open{display:flex;}
.panel-box{background:var(--c-surface);border-radius:14px;width:90%;max-width:420px;max-height:88vh;display:flex;flex-direction:column;overflow:hidden;border:0.5px solid rgba(255,255,255,0.08);}
.phead{padding:14px 16px 10px;border-bottom:0.5px solid rgba(255,255,255,0.08);flex-shrink:0;}
.pclose{float:right;background:none;border:none;font-size:18px;color:var(--c-muted);cursor:pointer;}
.pcolorbar{height:3px;border-radius:2px;width:36px;margin-bottom:6px;}
.pname{font-size:16px;font-weight:500;color:var(--c-text);margin-bottom:8px;}
.pstats{display:flex;gap:6px;}
.pstat{flex:1;background:rgba(255,255,255,0.05);border-radius:8px;padding:8px 6px;text-align:center;}
.pstatv{font-size:22px;font-weight:600;color:var(--c-warn);}
.pstatl{font-size:10px;color:var(--c-muted);margin-top:2px;}
.pitems{flex:1;overflow-y:auto;padding:10px 14px;display:flex;flex-direction:column;gap:7px;}
.icard{background:rgba(255,255,255,0.04);border-radius:9px;padding:10px 12px;border-left:3px solid var(--c-crit);}
.icard.sobra{border-left-color:var(--c-warn);}
.icard-name{font-size:12px;font-weight:500;color:var(--c-text);line-height:1.35;margin-bottom:3px;}
.icard-meta{font-size:10px;color:var(--c-muted);margin-bottom:6px;}
.icard-bar{display:flex;align-items:center;gap:7px;}
.ibar-track{flex:1;height:5px;background:rgba(255,255,255,0.08);border-radius:3px;overflow:hidden;}
.ibar-fill{height:100%;border-radius:3px;transition:width .6s ease;}
.icard-nums{font-size:10px;color:var(--c-muted);white-space:nowrap;}
.icard-diff{font-size:13px;font-weight:700;padding:3px 10px;border-radius:20px;background:rgba(255,90,90,0.15);color:var(--c-crit);min-width:40px;text-align:center;}
.icard-diff.pos{background:var(--c-warn-soft);color:var(--c-warn);}
</style>
</head>
<body>
<div class="card">
  <div class="card-header">
    <div>
      <p class="card-title">Divergências por cooperado</p>
      <p class="card-subtitle">__TOTAL__ divergências \u00b7 clique para ver produtos</p>
    </div>
    <div class="legend">
      <span><span class="ldot" style="background:var(--c-crit);"></span>Faltas</span>
      <span><span class="ldot" style="background:var(--c-warn);"></span>Sobras</span>
    </div>
  </div>
  <div style="position:relative;width:100%;height:__CHART_H__px;">
    <canvas id="coop-chart"></canvas>
  </div>
</div>
<div class="panel-overlay" id="overlay">
  <div class="panel-box">
    <div class="phead">
      <button class="pclose" onclick="closePanel()">\u2715</button>
      <div class="pcolorbar" id="pcolorbar"></div>
      <div class="pname" id="pname"></div>
      <div class="pstats" id="pstats"></div>
    </div>
    <div class="pitems" id="pitems"></div>
  </div>
</div>
<script src="https://cdnjs.cloudflare.com/ajax/libs/Chart.js/4.4.1/chart.umd.js"></script>
<script>
const dados=__DADOS__;
const SEM_COOP='SEM COOPERADO';
const CLR_FALTA='#FF5A5A';
const CLR_SOBRA='#FFB020';
const CLR_EXCEP='#8E9096';
const CLR_LABEL='rgba(255,255,255,0.75)';
const coopMap={};
dados.forEach((d,i)=>{
  const totF=d.itens.filter(it=>it.diff<0).reduce((s,it)=>s+Math.abs(it.diff),0);
  const totS=d.itens.filter(it=>it.diff>0).reduce((s,it)=>s+it.diff,0);
  if(totF>0||totS>0) coopMap[d.coop]={totF,totS,idx:i};
});
const sorted=Object.entries(coopMap).sort((a,b)=>(b[1].totF+b[1].totS)-(a[1].totF+a[1].totS));
const labels=sorted.map(x=>x[0]);
const valsF=sorted.map(x=>x[1].totF);
const valsS=sorted.map(x=>x[1].totS);
const idxs=sorted.map(x=>x[1].idx);
function labelColor(lbl){return lbl.toUpperCase()===SEM_COOP?CLR_EXCEP:CLR_LABEL;}
function openPanel(dataIdx){
  const d=dados[dataIdx];
  const faltas=d.itens.filter(i=>i.diff<0);
  const sobras=d.itens.filter(i=>i.diff>0);
  const totF=faltas.reduce((s,i)=>s+Math.abs(i.diff),0);
  const totS=sobras.reduce((s,i)=>s+i.diff,0);
  const isExcep=d.coop.toUpperCase()===SEM_COOP;
  const col=isExcep?CLR_EXCEP:CLR_SOBRA;
  document.getElementById('pcolorbar').style.background=col;
  document.getElementById('pname').textContent=d.coop;
  let statsHtml=`<div class="pstat"><div class="pstatv" style="color:${CLR_FALTA}">${totF}</div><div class="pstatl">unid. faltando</div></div>`;
  if(totS>0) statsHtml+=`<div class="pstat"><div class="pstatv">${totS}</div><div class="pstatl">unid. sobrando</div></div>`;
  statsHtml+=`<div class="pstat"><div class="pstatv" style="color:var(--c-text-2)">${faltas.length+sobras.length}</div><div class="pstatl">produtos</div></div>`;
  document.getElementById('pstats').innerHTML=statsHtml;
  const pi=document.getElementById('pitems');
  pi.innerHTML='';
  const allItems=[...faltas.sort((a,b)=>a.diff-b.diff),...sobras.sort((a,b)=>b.diff-a.diff)];
  allItems.forEach(it=>{
    const isSobra=it.diff>0;
    const barCol=isSobra?CLR_SOBRA:CLR_FALTA;
    const maxV=isSobra?Math.max(it.fis,it.sis):it.sis;
    const fillV=isSobra?it.sis:it.fis;
    const pct=maxV>0?Math.round((fillV/maxV)*100):0;
    const diffClass=isSobra?'icard-diff pos':'icard-diff';
    const sign=it.diff>0?'+':'';
    const c=document.createElement('div');
    c.className=isSobra?'icard sobra':'icard';
    c.innerHTML=`
      <div class="icard-name">${it.p}</div>
      <div class="icard-meta">C\u00f3d: ${it.cod} \u00b7 ${it.cat}</div>
      <div class="icard-bar">
        <div class="ibar-track"><div class="ibar-fill" style="width:${pct}%;background:${barCol};"></div></div>
        <span class="icard-nums">${it.fis}/${it.sis}</span>
        <span class="${diffClass}">${sign}${it.diff}</span>
      </div>`;
    pi.appendChild(c);
  });
  document.getElementById('overlay').classList.add('open');
}
function closePanel(){document.getElementById('overlay').classList.remove('open');}
document.getElementById('overlay').addEventListener('click',function(e){if(e.target===this)closePanel();});
document.addEventListener('keydown',function(e){if(e.key==='Escape')closePanel();});
new Chart(document.getElementById('coop-chart'),{
  type:'bar',
  data:{
    labels,
    datasets:[
      {
        label:'Faltas',
        data:valsF,
        backgroundColor:'rgba(255,90,90,0.82)',
        hoverBackgroundColor:CLR_FALTA,
        borderRadius:{topLeft:4,bottomLeft:4,topRight:0,bottomRight:0},
        borderSkipped:false,
        stack:'div',
      },
      {
        label:'Sobras',
        data:valsS,
        backgroundColor:'rgba(255,176,32,0.78)',
        hoverBackgroundColor:CLR_SOBRA,
        borderRadius:{topLeft:0,bottomLeft:0,topRight:4,bottomRight:4},
        borderSkipped:false,
        stack:'div',
      }
    ]
  },
  options:{
    indexAxis:'y',
    responsive:true,
    maintainAspectRatio:false,
    plugins:{
      legend:{display:false},
      tooltip:{
        backgroundColor:'#1C1D21',
        borderColor:'rgba(255,255,255,0.08)',
        borderWidth:1,
        titleColor:'rgba(255,255,255,0.85)',
        bodyColor:'rgba(255,255,255,0.6)',
        padding:10,
        callbacks:{
          label:ctx=>{
            const v=Math.abs(ctx.parsed.x);
            if(v===0) return null;
            return ` ${v} unid. ${ctx.dataset.label==='Faltas'?'faltando':'sobrando'}`;
          }
        }
      }
    },
    scales:{
      x:{
        stacked:true,
        grid:{color:'rgba(255,255,255,0.05)',drawBorder:false},
        border:{display:false},
        ticks:{font:{size:11},color:'rgba(255,255,255,0.5)'}
      },
      y:{
        stacked:true,
        grid:{display:false},
        border:{display:false},
        ticks:{
          font:{size:12,weight:'500',family:"'IBM Plex Sans',system-ui,sans-serif"},
          color:ctx=>labelColor(labels[ctx.index]||''),
          callback:v=>typeof v==='string'?v.toUpperCase():(labels[v]||'').toUpperCase()
        }
      }
    },
    categoryPercentage:0.45,
    barPercentage:0.95,
    onClick(evt,els){if(els.length>0)openPanel(idxs[els[0].index]);},
    onHover(evt,els){evt.native.target.style.cursor=els.length>0?'pointer':'default';}
  }
});
</script>
</body>
</html>"""
            _n_coops = len(_chart_groups)
            _chart_h = max(280, _n_coops * 48 + 60)
            _total_div_count = len(df_div)
            _html_divbar = _html_divbar.replace("__DADOS__", _dados_json)
            _html_divbar = _html_divbar.replace("__CHART_H__", str(_chart_h))
            _html_divbar = _html_divbar.replace("__TOTAL__", str(_total_div_count))
            import iframe_compat as _stcv1_divbar
            _stcv1_divbar.html(_html_divbar, height=_chart_h + 140)

            # --- Filtro / Agrupamento por cooperado e produto ---
            coop_unicos = sorted([
                c for c in df_div["cooperado"].dropna().astype(str).unique()
                if c.strip()
            ])
            prod_unicos = sorted([
                p for p in df_div["produto"].dropna().astype(str).unique()
                if p.strip()
            ])
            _c1, _c2, _c3 = st.columns([2, 2, 1])
            with _c1:
                _filtro_obs = st.selectbox("Cooperado", ["Todos"] + coop_unicos, key="div_filtro_obs")
            with _c2:
                _filtro_prod = st.selectbox("Produto", ["Todos"] + prod_unicos, key="div_filtro_prod")
            with _c3:
                _agrupar = st.checkbox("Agrupar", value=True, key="div_agrupar")
            # Injeta JS local para suprimir popup de gerenciador de senhas no selectbox
            import iframe_compat as _stc_div
            _stc_div.html("""<script>
            (function(){
              function _fix(){
                var _ds=[];
                try{if(window.parent&&window.parent.document)_ds.push(window.parent.document);}catch(e){}
                try{if(window.top&&window.top.document&&window.top.document!==(_ds[0]||null))_ds.push(window.top.document);}catch(e){}
                _ds.forEach(function(d){
                  try{
                    d.querySelectorAll('input,select,textarea').forEach(function(el){
                      el.setAttribute('autocomplete','new-password');
                      el.setAttribute('data-lpignore','true');
                      el.setAttribute('data-form-type','other');
                      el.setAttribute('data-1p-ignore','true');
                    });
                  }catch(e){}
                });
              }
              _fix();
              [50,150,300,600,1000,2000].forEach(function(t){setTimeout(_fix,t);});
            })();
            </script>""", height=0)

            if _filtro_obs != "Todos":
                df_div = df_div[df_div["cooperado"].fillna("").astype(str).str.strip() == _filtro_obs]
            if _filtro_prod != "Todos":
                df_div = df_div[df_div["produto"].fillna("").astype(str).str.strip() == _filtro_prod]

            if _agrupar:
                df_div = df_div.copy()
                df_div["_obs_sort"] = df_div["cooperado"].fillna("").astype(str).str.strip()
                # Ordena grupos pelo criado_em mais recente do grupo (mais novo primeiro)
                _group_newest = df_div.groupby("_obs_sort")["criado_em"].transform("max")
                df_div["_group_newest"] = _group_newest
                df_div = df_div.sort_values(["_group_newest", "criado_em"], ascending=[False, False])
                df_div = df_div.drop(columns=["_group_newest"])

            # Paleta de cores discretas por pessoa (tema escuro)
            _PERSON_PALETTE = [
                {"h_bg": "rgba(123,155,255,0.16)", "h_bd": "#7B9BFF", "h_tx": "#7B9BFF", "c_bg": "rgba(123,155,255,0.06)"},  # azul
                {"h_bg": "rgba(76,195,138,0.16)", "h_bd": "#4CC38A", "h_tx": "#4CC38A", "c_bg": "rgba(76,195,138,0.06)"},  # verde
                {"h_bg": "rgba(244,114,182,0.16)", "h_bd": "#F472B6", "h_tx": "#F472B6", "c_bg": "rgba(244,114,182,0.06)"},  # rosa
                {"h_bg": "rgba(255,176,32,0.16)", "h_bd": "#FFB020", "h_tx": "#FFB020", "c_bg": "rgba(255,176,32,0.06)"},  # laranja
                {"h_bg": "rgba(182,156,255,0.16)", "h_bd": "#B69CFF", "h_tx": "#B69CFF", "c_bg": "rgba(182,156,255,0.06)"},  # roxo
                {"h_bg": "rgba(60,207,191,0.16)", "h_bd": "#3CCFBF", "h_tx": "#3CCFBF", "c_bg": "rgba(60,207,191,0.06)"},  # ciano
                {"h_bg": "rgba(242,183,5,0.16)", "h_bd": "#F2B705", "h_tx": "#F2B705", "c_bg": "rgba(242,183,5,0.06)"},  # âmbar
                {"h_bg": "rgba(156,204,101,0.16)", "h_bd": "#9CCC65", "h_tx": "#9CCC65", "c_bg": "rgba(156,204,101,0.06)"},  # lima
            ]
            # Mapeia cada grupo para uma cor fixa
            _group_color_map = {}
            _color_idx_counter = 0
            for _g in df_div["cooperado"].fillna("").astype(str).str.strip().unique():
                _gname = _g if _g else "Sem cooperado"
                if _gname not in _group_color_map:
                    _group_color_map[_gname] = _PERSON_PALETTE[_color_idx_counter % len(_PERSON_PALETTE)]
                    _color_idx_counter += 1

            # --- Agrega divergências do mesmo produto (mesmo código + cooperado) ---
            _div_agg_seen: dict = {}
            _div_agg_list: list = []
            for _, _row in df_div.iterrows():
                _coop_val = str(_row["cooperado"]).strip() if pd.notnull(_row.get("cooperado")) else ""
                _cod_val = str(_row["codigo"])
                _agg_key = (_coop_val, _cod_val)
                _row_delta = int(_row["delta"]) if pd.notnull(_row.get("delta")) else 0
                if _agg_key not in _div_agg_seen:
                    _div_agg_seen[_agg_key] = len(_div_agg_list)
                    _div_agg_list.append({
                        "ids": [int(_row["id"])],
                        "codigo": _cod_val,
                        "produto": str(_row["produto"]),
                        "categoria": str(_row["categoria"]),
                        "delta": _row_delta,
                        "status": str(_row["status"]),
                        "cooperado": str(_row["cooperado"]) if pd.notnull(_row.get("cooperado")) else "",
                        "qtd_sistema": int(_row["qtd_sistema"]) if pd.notnull(_row.get("qtd_sistema")) else 0,
                        "criado_em": str(_row["criado_em"]),
                    })
                else:
                    _agg_idx = _div_agg_seen[_agg_key]
                    _div_agg_list[_agg_idx]["ids"].append(int(_row["id"]))
                    _div_agg_list[_agg_idx]["delta"] += _row_delta
            # Recalcula status com base no delta somado
            for _agg_entry in _div_agg_list:
                _agg_entry["status"] = "falta" if _agg_entry["delta"] < 0 else "sobra"
            df_div_agg = pd.DataFrame(_div_agg_list) if _div_agg_list else pd.DataFrame(
                columns=["ids", "codigo", "produto", "categoria", "delta", "status", "cooperado", "qtd_sistema", "criado_em"]
            )
            # Garante que itens do mesmo cooperado ficam consecutivos (evita cabeçalho duplicado
            # quando dois grupos têm o mesmo _group_newest e suas linhas se intercalam no sort acima)
            if _agrupar and not df_div_agg.empty:
                _agg_newest = df_div_agg.groupby("cooperado", sort=False)["criado_em"].transform("max")
                df_div_agg = df_div_agg.assign(_group_newest=_agg_newest).sort_values(
                    ["_group_newest", "cooperado", "criado_em"], ascending=[False, True, False]
                ).drop(columns=["_group_newest"]).reset_index(drop=True)

            _prev_obs_group = None
            for _, item in df_div_agg.iterrows():
                status_cor = "#FF5A5A" if item["status"] == "falta" else "#FFB020"
                status_label = "⬇️ FALTA" if item["status"] == "falta" else "⬆️ SOBRA"
                delta = int(item["delta"]) if pd.notnull(item["delta"]) else 0
                qtd_s = int(item["qtd_sistema"]) if pd.notnull(item["qtd_sistema"]) else 0
                qtd_f = qtd_s + delta
                cooperado = str(item["cooperado"]) if pd.notnull(item.get("cooperado")) and str(item.get("cooperado", "")).strip() else ""
                _item_ids = item["ids"] if isinstance(item["ids"], list) else [item["ids"]]

                _grp_name = cooperado if cooperado else "Sem cooperado"
                _grp_color = _group_color_map.get(_grp_name, _PERSON_PALETTE[0])

                # Cabeçalho de grupo ao agrupar por cooperado
                if _agrupar:
                    _obs_group = _grp_name
                    if _obs_group != _prev_obs_group:
                        _count_group = len(df_div_agg[df_div_agg["cooperado"].fillna("").astype(str).str.strip() == (cooperado if cooperado else "")])
                        st.markdown(
                            f'<div style="margin:14px 0 6px;padding:6px 12px;background:{_grp_color["h_bg"]};border-left:4px solid {_grp_color["h_bd"]};border-radius:4px;">'
                            f'<span style="color:{_grp_color["h_tx"]};font-weight:700;font-size:0.82rem;">👤 {_hx(_obs_group)}</span>'
                            f'<span style="color:var(--c-muted);font-size:0.72rem;margin-left:8px;">{_count_group} item(s)</span>'
                            f'</div>',
                            unsafe_allow_html=True,
                        )
                        _prev_obs_group = _obs_group

                col_info, col_btn = st.columns([5, 1])
                with col_info:
                    _merged_badge = (f'<span style="color:var(--c-muted);font-size:0.65rem;margin-left:4px;">({len(_item_ids)} registros)</span>' if len(_item_ids) > 1 else '')
                    st.markdown(
                        f'<div style="background:{_grp_color["c_bg"]};border:1px solid {_grp_color["h_bd"]}33;border-left:3px solid {_grp_color["h_bd"]}88;border-radius:8px;padding:10px 14px;margin-bottom:4px;">'
                        f'<div style="display:flex;justify-content:space-between;align-items:center;">'
                        f'<span style="color:var(--c-text);font-weight:700;font-size:0.85rem;">{_hx(item["produto"])}{_merged_badge}</span>'
                        f'<span style="color:{status_cor};font-size:0.7rem;font-weight:700;">{status_label} {abs(delta)}</span></div>'
                        f'<div style="margin-top:4px;display:flex;gap:12px;flex-wrap:wrap;">'
                        f'<span style="color:var(--c-muted);font-size:0.78rem;">Cod: <b style="color:var(--c-text-2);">{_hx(item["codigo"])}</b></span>'
                        f'<span style="color:var(--c-muted);font-size:0.65rem;">{_hx(item["categoria"])}</span>'
                        f'<span style="color:var(--c-muted);font-size:0.65rem;">Sistema: <b style="color:var(--c-text-2);">{qtd_s}</b> · Físico: <b style="color:var(--c-text-2);">{qtd_f}</b></span>'
                        + (f'<span style="color:var(--c-muted);font-size:0.75rem;">Cooperado: <i style="color:{_grp_color["h_tx"]};">{_hx(cooperado)}</i></span>' if cooperado else '')
                        + f'</div></div>',
                        unsafe_allow_html=True,
                    )
                with col_btn:
                    _btn_key = f"div_{'_'.join(str(i) for i in _item_ids)}"
                    if st.button("✅", key=_btn_key, help="Resolver divergência manualmente"):
                        _bp_outras = _bp_outras_abertas(_item_ids)
                        if _bp_outras:
                            # Pergunta antes: o mesmo cooperado tem outras abertas do mesmo dia.
                            st.session_state["_bp_confirmar"] = {"key": _btn_key, "ids": list(_item_ids),
                                                                 "outras": _bp_outras}
                        else:
                            _bp_registrar_baixas(_item_ids)
                            for _rid in _item_ids:
                                resolver_divergencia(int(_rid))
                            get_divergencias.clear()
                            get_historico_divergencias.clear()
                            get_baixas_parciais.clear()
                            st.rerun()

                _bp_conf = st.session_state.get("_bp_confirmar")
                if _bp_conf and _bp_conf.get("key") == _btn_key:
                    _bp_lista = "; ".join(
                        f"{o['codigo']} {o['produto']} ({_bp_fmt_qtd(o['produto'], o['delta'])})"
                        for o in _bp_conf["outras"]
                    )
                    st.warning(
                        f"Esse cooperado ainda tem {len(_bp_conf['outras'])} aberta(s) do mesmo dia: "
                        f"{_bp_lista}. Confirma?"
                    )
                    _bpc1, _bpc2 = st.columns(2)
                    with _bpc1:
                        if st.button("Confirmar", key=f"bp_sim_{_btn_key}", type="primary", use_container_width=True):
                            st.session_state.pop("_bp_confirmar", None)
                            _bp_registrar_baixas(_bp_conf["ids"])
                            for _rid in _bp_conf["ids"]:
                                resolver_divergencia(int(_rid))
                            get_divergencias.clear()
                            get_historico_divergencias.clear()
                            get_baixas_parciais.clear()
                            st.rerun()
                    with _bpc2:
                        if st.button("Cancelar", key=f"bp_nao_{_btn_key}", use_container_width=True):
                            st.session_state.pop("_bp_confirmar", None)
                            st.rerun()

                # Alerta de estocado de cooperado (apenas para faltas)
                if item["status"] == "falta":
                    estocados_match = get_estocados_por_produto(str(item["produto"]))
                    if estocados_match:
                        detalhes = ", ".join([
                            f"{coop} ({qtd} un.)" for coop, qtd, _ in estocados_match
                        ])
                        st.warning(
                            f"📦 Possível retirada indevida de estocado — "
                            f"{item['produto']} possui estocado de cooperado(s): {detalhes}"
                        )

        # Alerta de baixa parcial: no fim da aba, depois da lista.
        _render_baixas_parciais()

    if _dash_tab == _TAB_REPOR:
        if df_reposicao.empty:  # Repor na Loja
            st.success("Nenhum produto pendente de reposição! 🎉")
        else:

            for _, item in df_reposicao.iterrows():
                try:
                    dias = (datetime.now(tz=_BRT).replace(tzinfo=None) - datetime.strptime(item["criado_em"], "%Y-%m-%d %H:%M:%S")).days
                except (ValueError, TypeError):
                    dias = 0
                tempo = "hoje" if dias == 0 else ("ontem" if dias == 1 else f"{dias}d atrás")
                qtd_v = int(item["qtd_vendida"]) if pd.notnull(item["qtd_vendida"]) else 0
                qtd_e = int(item["qtd_estoque"]) if pd.notnull(item.get("qtd_estoque")) else 0

                col_info, col_btn = st.columns([5, 1])
                with col_info:
                    st.markdown(
                        f'<div class="repor-item" style="background:var(--c-surface-2);border:1px solid var(--c-line);border-radius:12px;padding:10px 14px;margin-bottom:4px;">'
                        f'<div style="display:flex;justify-content:space-between;align-items:center;">'
                        f'<span style="color:var(--c-text);font-weight:700;font-size:0.85rem;">{item["produto"]}</span>'
                        f'<span style="color:var(--c-info);font-size:0.6rem;font-family:monospace;">{tempo}</span></div>'
                        f'<div style="margin-top:4px;display:flex;gap:12px;">'
                        f'<span style="color:var(--c-muted);font-size:0.78rem;">Cod: <b style="color:var(--c-text-2);">{item["codigo"]}</b></span>'
                        f'<span style="color:var(--c-muted);font-size:0.65rem;">{item["categoria"]}</span>'
                        f'<span style="color:var(--c-warn-ink);font-size:0.65rem;font-weight:700;">Estoque: {qtd_e} → Repor: {qtd_v}</span>'
                        f'</div></div>',
                        unsafe_allow_html=True,
                    )
                with col_btn:
                    if st.button("✅", key=f"repor_{item['id']}", help="Marcar como reposto"):
                        marcar_reposto(int(item["id"]))
                        get_reposicao_pendente.clear()
                        st.rerun()

        # ── Registrar divergência manual ─────────────────────────────────────
        st.markdown("---")
        with st.expander("⚠️ Registrar divergência de contagem", expanded=False):
            df_est_corr = get_current_stock()
            if df_est_corr.empty:
                st.info("Carregue o estoque mestre para usar esta função.")
            else:
                senha_div = st.text_input(
                    "🔑 Senha para edição",
                    type="password",
                    key="repor_manual_senha",
                    placeholder="Digite a senha…",
                )
                if senha_div and not _senha_confere(senha_div, EDIT_PASSWORD):
                    st.error("Senha incorreta.")

                if _senha_confere(senha_div, EDIT_PASSWORD):

                    st.caption(
                        "Selecione o produto e informe **quantos estão sobrando** (+) "
                        "ou **faltando** (−) em relação ao que o sistema mostra. "
                        "O valor do sistema **não é alterado** — apenas a divergência é registrada."
                    )
                    opcoes_corr = [
                        f"{r['codigo']} — {r['produto']}"
                        for _, r in df_est_corr.iterrows()
                    ]
                    sel_corr = st.selectbox(
                        "Produto",
                        options=opcoes_corr,
                        index=0,
                        key="repor_manual_prod_sel",
                        placeholder="Digite código ou nome do produto…",
                    )
                    if sel_corr:
                        cod_corr = sel_corr.split(" — ")[0].strip()
                        row_corr = df_est_corr[df_est_corr["codigo"] == cod_corr]
                        if not row_corr.empty:
                            qtd_atual = int(row_corr["qtd_sistema"].iloc[0])
                            cat_corr  = str(row_corr["categoria"].iloc[0])

                            # Divergências já registradas para este produto
                            _divs_prod = get_divergencias()
                            _divs_prod = _divs_prod[_divs_prod["codigo"] == cod_corr] if not _divs_prod.empty else _divs_prod
                            _n_divs = len(_divs_prod)
                            _divs_resumo = ""
                            if _n_divs > 0:
                                _partes = [f"{r['cooperado'] or 'sem nome'} ({'+' if r['delta']>0 else ''}{int(r['delta'])})" for _, r in _divs_prod.iterrows()]
                                _divs_resumo = " · ".join(_partes)

                            st.markdown(
                                f'<div style="background:var(--c-surface-2);border:1px solid var(--c-line);'
                                f'border-radius:8px;padding:10px 14px;margin:6px 0;">'
                                f'<span style="color:var(--c-text-2);font-size:0.75rem;">Sistema: </span>'
                                f'<span style="color:var(--c-text);font-weight:700;">{qtd_atual} un.</span>'
                                f'&nbsp;&nbsp;<span style="color:var(--c-muted);font-size:0.7rem;">{cat_corr}</span>'
                                + (f'<br><span style="color:var(--c-warn-ink);font-size:0.7rem;">⚠️ {_n_divs} divergência(s) registrada(s): {_divs_resumo}</span>' if _n_divs > 0 else '')
                                + f'</div>',
                                unsafe_allow_html=True,
                            )

                            delta_corr = st.number_input(
                                "Diferença (+sobrando / −faltando)",
                                min_value=-9999,
                                max_value=9999,
                                value=0,
                                step=1,
                                key="repor_manual_delta",
                                help="Ex: sistema diz 11, físico tem 12 → digite +1. "
                                     "Sistema diz 11, físico tem 9 → digite −2.",
                            )

                            obs_corr = st.text_input(
                                "Nome do cooperado",
                                value="",
                                key="repor_manual_obs",
                                placeholder="Ex: Rubens Pinto, Maria Julia…",
                            )

                            if delta_corr != 0:
                                cor = "#4CC38A" if delta_corr > 0 else "#FF5A5A"
                                tipo = "sobra" if delta_corr > 0 else "falta"
                                sinal = "+" if delta_corr > 0 else ""
                                st.markdown(
                                    f'<div style="color:{cor};font-size:0.8rem;margin-top:4px;">'
                                    f'Será registrada <b>{tipo}</b> de <b>{sinal}{delta_corr} un.</b> '
                                    f'(físico: {qtd_atual + delta_corr} un. · sistema: {qtd_atual} un.)</div>',
                                    unsafe_allow_html=True,
                                )

                            if st.button(
                                "⚠️ Registrar divergência",
                                type="primary",
                                use_container_width=True,
                                key="repor_manual_btn",
                                disabled=(delta_corr == 0),
                            ):
                                ok, msg = registrar_divergencia_manual(cod_corr, int(delta_corr), obs_corr)
                                if ok:
                                    st.success(msg)
                                    # Cruzar com estocados de cooperados
                                    _prod_nome = str(row_corr["produto"].iloc[0]) if not row_corr.empty else cod_corr
                                    _est_match = get_estocados_por_produto(_prod_nome)
                                    if _est_match:
                                        _det = ", ".join(
                                            f"{_c} ({_q} un.)" for _c, _q, _ in _est_match
                                        )
                                        st.warning(
                                            f"📦 Atenção: **{_prod_nome}** possui estocado de cooperado(s): {_det}. "
                                            f"Verifique se a retirada foi feita do estocado correto."
                                        )
                                    get_divergencias.clear()
                                    get_historico_divergencias.clear()
                                    st.rerun()
                                else:
                                    st.error(msg)

    if _dash_tab == _TAB_VENDAS:
        df_vendas = get_vendas_historico()
        build_vendas_tab(df_vendas)

        # ── Conferência GV ────────────────────────────────────────────────────
        st.markdown("---")
        st.markdown("#### 🔵 Conferência — Vendas × Divergências / Faturamento GV")

        # Possível faturamento (Check 2 automático)
        _alertas_conf = checar_reconciliacao_gv()
        _al_poss = [a for a in _alertas_conf if a.get("status") == "possivel_faturamento"]

        _fmt_dia_br = _fmt_dia_iso_br
        _ic_nivel = {"bate": "🎯", "cobre": "📦"}

        def _linha_pf(_a, _cor, _borda, _fundo, _titulo):
            _itens = _a.get("itens_possiveis", [])
            _prods = " · ".join(
                f'{_ic_nivel.get(i["nivel"], "")} {_esc_html.escape((i["produto"] or "")[:32])} '
                f'<span style="color:var(--c-text)">falta {abs(i["delta"])} · vendeu '
                f'{i["qtd_vendida"]}</span>'
                for i in _itens[:6]
            )
            if len(_itens) > 6:
                _prods += f" +{len(_itens) - 6}"
            return (
                f'<div style="padding:8px 14px;border-radius:8px;'
                f'background:{_fundo};border:1px solid {_borda};'
                f'margin-bottom:6px;font-size:0.83rem;">'
                f'{_titulo} <b style="color:{_cor}">{_esc_html.escape(_a["cooperado"])}</b>'
                f'<span style="color:var(--c-text);margin-left:6px;">· tudo vendido em '
                f'{_fmt_dia_br(_a.get("dia_venda"))}</span>'
                f'<div style="color:var(--c-muted);font-size:0.75rem;margin-top:2px;">'
                f'{_prods}</div></div>'
            )

        if _al_poss:
            # Nível 1 — todas as faltas do dia batem (venda ≈ falta)
            _bate = [a for a in _al_poss if a.get("nivel") == "bate_certinho"]
            # Nível 2 — todas casam, mas alguma só porque a venda passou da falta
            _cobre = [a for a in _al_poss if a.get("nivel") == "vendas_cobrem"]
            if _bate:
                st.markdown(
                    f"**🎯 Bate certinho** — num mesmo dia, cada falta vendeu de 100% a "
                    f"{1 + _QTD_MATCH_TOLERANCIA:.0%} da falta"
                )
                st.markdown(
                    '<div style="margin-bottom:8px;">' + "".join(
                        _linha_pf(_a, "var(--c-ok)", "rgba(76,195,138,0.45)",
                                  "rgba(76,195,138,0.08)", "🎯 <b>Possível faturamento:</b>")
                        for _a in _bate
                    ) + "</div>",
                    unsafe_allow_html=True,
                )
            if _cobre:
                st.markdown(
                    f"**📦 Vendas cobrem a falta** — num mesmo dia todas as faltas vendidas, "
                    f"alguma acima de {1 + _QTD_MATCH_TOLERANCIA:.0%} da falta (sinal mais fraco: confira)"
                )
                st.markdown(
                    '<div style="margin-bottom:8px;">' + "".join(
                        _linha_pf(_a, "var(--c-info)", "rgba(123,155,255,0.35)",
                                  "rgba(123,155,255,0.08)", "📦 <b>Possível faturamento:</b>")
                        for _a in _cobre
                    ) + "</div>",
                    unsafe_allow_html=True,
                )
        else:
            st.caption("Nenhum possível faturamento: nenhum cooperado com todas as faltas vendidas num mesmo dia.")

        # ── Diagnóstico: por que não disparou? ────────────────────────────────
        with st.expander("🔎 Diagnóstico — por que não disparou?", expanded=False):
            _diag = diagnosticar_possivel_faturamento()
            if _diag.get("erro"):
                st.error(f"Erro no diagnóstico: {_diag['erro']}")
            st.caption(
                f"Último lançamento de vendas: **{_diag.get('data_ref_vend') or '—'}** · "
                f"{_diag.get('n_vend', 0)} código(s) vendidos nele · "
                f"{_diag.get('n_div_window', 0)} divergência(s) com cooperado nos últimos "
                f"{_POSSIVEL_FAT_MAX_DIAS_DIV} dias."
            )
            st.caption(
                f"Regra: o cooperado paga tudo de uma vez. Dispara se existir um dia de venda em que "
                f"TODAS as faltas abertas dele lançadas até aquele dia foram vendidas no dia (venda ≥ falta). "
                f"Selo: 🎯 venda até {1 + _QTD_MATCH_TOLERANCIA:.0%} da falta, 📦 acima disso. "
                f"Venda menor que a falta ou sem venda no dia derruba o dia. Mínimo de {_POSSIVEL_FAT_MIN_ELEGIVEIS} faltas; "
                f"códigos irmãos contam como o mesmo produto; sobras não entram. "
                f"Mais de um dia: o com mais faltas casando (empate: o mais antigo)."
            )
            _coops = _diag.get("cooperados", [])
            if not _coops:
                st.info(
                    "Nenhum cooperado com divergência aberta (com nome de cooperado) "
                    "nos últimos dias. Verifique se a divergência foi registrada com o "
                    "cooperado e se há vendas lançadas desde então."
                )
            _nivel_txt = {"bate": "🎯 bate certinho", "cobre": "📦 cobre"}
            for _c in _coops:
                _icon = "✅" if _c["qualifica"] else "❌"
                _niv = {"bate_certinho": " · 🎯 bate certinho",
                        "vendas_cobrem": " · 📦 vendas cobrem a falta"}.get(_c.get("nivel"), "")
                st.markdown(
                    f"{_icon} **{_c['cooperado']}** — {_c['motivo']}{_niv} "
                    f"· faltas no dia: {_c['n_faltas_dia']}, 🎯 {_c.get('n_bate', 0)}, "
                    f"📦 {_c.get('n_cobre', 0)}, itens: {_c['n_itens']}"
                )
                _dia_c = _fmt_dia_br(_c["dia"]) if _c.get("dia") else "—"
                _rows_diag = []
                for _d in _c["detalhes"]:
                    if _d["entrou_no_dia"]:
                        _nv = _nivel_txt.get(_d["nivel"]) or "❌ impediu"
                    elif _d["delta"] < 0:
                        _nv = f"lançada depois de {_dia_c}"
                    else:
                        _nv = "sobra (não entra)"
                    # texto em todas: misturar "—" com int quebra o Arrow
                    _rows_diag.append({
                        "Produto": (_d["produto"] or "")[:35],
                        "Código": _d["codigo"],
                        f"Falta em {_dia_c}": "—" if _d["falta_no_dia"] is None else str(_d["falta_no_dia"]),
                        f"Venda em {_dia_c}": "—" if _d["vendido_no_dia"] is None else str(_d["vendido_no_dia"]),
                        "Nível": _nv,
                        "Vendido desde": _fmt_dia_br(_d.get("vendas_desde")),
                        "Qtd vendida no período": "sem venda" if _d["qtd_vend"] is None else str(_d["qtd_vend"]),
                    })
                if _rows_diag:
                    st.dataframe(pd.DataFrame(_rows_diag), hide_index=True, use_container_width=True)

        _data_gv = get_data_ref_faturamento_gv()
        with st.expander(
            f"📤 Importar Faturamento GV (Excel/CSV){' · carregado: ' + _data_gv if _data_gv else ''}",
            expanded=False,
        ):
            st.markdown(
                "Opcional — importe a planilha do GV para comparação de quantidades faturadas. "
                "Colunas necessárias: **CODIGO**, **COOPERADO** e **QTD FATURADA**."
            )
            _gv_file = st.file_uploader(
                "Planilha GV",
                type=["xlsx", "xls", "csv"],
                label_visibility="collapsed",
                key="gv_upload_file",
            )
            _gv_data_ref = st.date_input(
                "Data de referência do faturamento",
                value=datetime.now(tz=_BRT).date(),
                key="gv_data_ref",
            )
            if _gv_file is not None:
                try:
                    if _gv_file.name.endswith(".csv"):
                        _df_gv = pd.read_csv(_gv_file, dtype=str)
                    else:
                        _df_gv = pd.read_excel(_gv_file, dtype=str)
                    _gv_ok, _gv_records, _gv_msg = parse_faturamento_gv_excel(_df_gv)
                    if _gv_ok:
                        st.success(f"✅ {_gv_msg}")
                        with st.expander("👁️ Preview", expanded=False):
                            st.dataframe(pd.DataFrame(_gv_records), hide_index=True, use_container_width=True, height=220)
                        if st.button("💾 Salvar Faturamento GV", type="primary", key="gv_salvar"):
                            _ok_gv, _msg_gv = save_faturamento_gv(_gv_records, _gv_data_ref.isoformat())
                            if _ok_gv:
                                st.success(_msg_gv)
                                st.session_state.pop("alertas_cache", None)
                                st.rerun()
                            else:
                                st.error(_msg_gv)
                    else:
                        st.error(f"❌ {_gv_msg}")
                except Exception as _e_gv:
                    st.error(f"❌ Erro ao ler arquivo: {_e_gv}")

        if _data_gv:
            _df_reconc = get_resumo_reconciliacao_gv()
            if not _df_reconc.empty:
                _n_div = int((_df_reconc["Divergência %"] > _GV_THRESHOLD_PCT).sum())
                _col_r1, _col_r2, _col_r3 = st.columns(3)
                _col_r1.metric("Cooperados (GV)", len(_df_reconc))
                _col_r2.metric("Com divergência GV", _n_div, delta=f">{_GV_THRESHOLD_PCT}%", delta_color="inverse")
                _col_r3.metric("Tolerância", f"{_GV_THRESHOLD_PCT}%")

                def _style_gv(row):
                    if row["Divergência %"] > _GV_THRESHOLD_PCT:
                        color = "rgba(255,90,90,0.12)" if row["Diferença"] < 0 else "rgba(255,176,32,0.10)"
                        return [f"background-color:{color}"] * len(row)
                    return [""] * len(row)

                st.dataframe(
                    _df_reconc.style.apply(_style_gv, axis=1).format({"Divergência %": "{:.1f}%", "Diferença": "{:+d}"}),
                    hide_index=True,
                    use_container_width=True,
                )

                if st.button("🗑️ Limpar Faturamento GV", key="gv_clear", help="Remove todos os dados de faturamento GV"):
                    try:
                        get_db().execute("DELETE FROM faturamento_gv")
                        get_db().commit()
                        sync_db()
                        st.session_state.pop("alertas_cache", None)
                        st.rerun()
                    except Exception as _e_del:
                        st.error(f"Erro: {_e_del}")

        if st.button("🔄 Verificar Alertas Agora", key="gv_check_now"):
            st.session_state.pop("alertas_cache", None)
            st.rerun()

    # ── Aba Última Venda ────────────────────────────────────────────────────
    if _dash_tab == _TAB_ULT_VENDA:
        st.markdown("### 🗓️ Última Venda Registrada por Produto")
        st.caption("Mostra a data da última planilha de vendas que incluiu cada produto e a quantidade vendida naquele dia.")

        _df_uv = get_ultima_venda_por_produto()

        if _df_uv.empty:
            st.info("Nenhuma venda registrada ainda. Importe uma planilha de vendas na aba **📈 Vendas**.")
        else:
            # ── Métricas rápidas ─────────────────────────────────────────
            _uv_datas = sorted(_df_uv["ultima_data"].unique(), reverse=True)
            _uv_ultima = _uv_datas[0] if _uv_datas else "—"
            try:
                _uv_ultima_fmt = datetime.strptime(_uv_ultima, "%Y-%m-%d").strftime("%d/%m/%Y")
            except Exception:
                _uv_ultima_fmt = _uv_ultima

            _uv_c1, _uv_c2, _uv_c3 = st.columns(3)
            _uv_c1.metric("Última data de venda", _uv_ultima_fmt)
            _uv_c2.metric("Produtos com venda registrada", len(_df_uv))
            # len(_uv_datas) conta datas de ÚLTIMA venda, não dias do histórico:
            # com todo mundo vendido no mesmo dia dava "1" mesmo havendo meses
            # de histórico. get_periodo_vendas() conta os data_upload distintos.
            _uv_c3.metric("Dias distintos no histórico", get_periodo_vendas())

            st.markdown("---")

            # ── Filtros ──────────────────────────────────────────────────
            _uv_col_f1, _uv_col_f2 = st.columns([3, 2])
            with _uv_col_f1:
                _uv_busca = st.text_input(
                    "🔍 Buscar produto",
                    placeholder="Nome ou código...",
                    key="uv_busca",
                    label_visibility="collapsed",
                )
            with _uv_col_f2:
                _uv_opcoes_data = ["Todas as datas"] + [
                    datetime.strptime(d, "%Y-%m-%d").strftime("%d/%m/%Y")
                    for d in _uv_datas
                ]
                _uv_sel_data = st.selectbox(
                    "Filtrar por data",
                    _uv_opcoes_data,
                    key="uv_sel_data",
                    label_visibility="collapsed",
                )

            # ── Aplica filtros ───────────────────────────────────────────
            _df_uv_show = _df_uv.copy()
            if _uv_busca.strip():
                _q = _uv_busca.strip().lower()
                _df_uv_show = _df_uv_show[
                    _df_uv_show["produto"].str.lower().str.contains(_q, na=False)
                    | _df_uv_show["codigo"].str.lower().str.contains(_q, na=False)
                ]
            if _uv_sel_data != "Todas as datas":
                try:
                    _uv_data_iso = datetime.strptime(_uv_sel_data, "%d/%m/%Y").strftime("%Y-%m-%d")
                    _df_uv_show = _df_uv_show[_df_uv_show["ultima_data"] == _uv_data_iso]
                except Exception:
                    pass

            # ── Formata para exibição ────────────────────────────────────
            _df_uv_disp = _df_uv_show[["codigo", "produto", "grupo", "ultima_data", "qtd_ultimo_dia", "qtd_total"]].copy()
            _df_uv_disp["ultima_data"] = _df_uv_disp["ultima_data"].apply(
                lambda d: datetime.strptime(d, "%Y-%m-%d").strftime("%d/%m/%Y") if d else "—"
            )
            _df_uv_disp.rename(columns={
                "codigo": "Código",
                "produto": "Produto",
                "grupo": "Grupo",
                "ultima_data": "Última Venda",
                "qtd_ultimo_dia": "Qtd no Dia",
                "qtd_total": "Qtd Total (histórico)",
            }, inplace=True)

            st.dataframe(
                _df_uv_disp,
                hide_index=True,
                use_container_width=True,
                height=min(600, 56 + len(_df_uv_disp) * 35),
                column_config={
                    "Última Venda": st.column_config.TextColumn("Última Venda", width="small"),
                    "Qtd no Dia": st.column_config.NumberColumn("Qtd no Dia", format="%d"),
                    "Qtd Total (histórico)": st.column_config.NumberColumn("Qtd Total (histórico)", format="%d"),
                },
            )

            st.caption(f"Exibindo {len(_df_uv_disp)} de {len(_df_uv)} produto(s).")

            # ── Detalhamento por dia de UM produto ───────────────────────
            # A tabela acima tem uma linha por produto (só a última venda).
            # Aqui abre o histórico completo do produto escolhido, um dia
            # por linha — inclusive dias fora dos 180 dias das outras abas.
            st.markdown("---")
            st.markdown("#### 📆 Detalhamento por dia")

            if _df_uv_show.empty:
                st.info("Nenhum produto no filtro acima. Ajuste a busca para escolher um produto.")
            else:
                _uv_mapa = {
                    f"{_r.codigo} — {_r.produto}": _r.codigo
                    for _r in _df_uv_show.itertuples(index=False)
                }
                _uv_label = st.selectbox(
                    "Produto",
                    list(_uv_mapa.keys()),
                    key="uv_prod_dia",
                    help="Lista limitada pela busca e pelo filtro de data acima.",
                )
                _uv_cod_sel = _uv_mapa.get(_uv_label, "")
                _df_uv_dias = get_vendas_dias_por_produto(_uv_cod_sel)

                if _df_uv_dias.empty:
                    st.info("Sem dias de venda registrados para este produto.")
                else:
                    _uv_qtds = pd.to_numeric(_df_uv_dias["qtd"], errors="coerce").fillna(0)
                    _uv_n_dias = len(_df_uv_dias)
                    _uv_total = int(_uv_qtds.sum())
                    _uv_media = _uv_qtds.mean()
                    _uv_primeiro = str(_df_uv_dias["dia"].iloc[-1])
                    _uv_ultimo = str(_df_uv_dias["dia"].iloc[0])

                    def _uv_fmt_dia(d):
                        try:
                            return datetime.strptime(str(d), "%Y-%m-%d").strftime("%d/%m/%Y")
                        except Exception:
                            return str(d)

                    _uv_d1, _uv_d2, _uv_d3 = st.columns(3)
                    _uv_d1.metric("Dias com venda", _uv_n_dias)
                    _uv_d2.metric("Total vendido", f"{_uv_total:,}".replace(",", "."))
                    _uv_d3.metric("Média por dia", f"{_uv_media:.1f} un.")

                    # Gráfico em ordem cronológica (a consulta vem do mais
                    # recente para o mais antigo, que é a ordem da tabela).
                    _df_uv_cron = _df_uv_dias.iloc[::-1]
                    _fig_uv = go.Figure()
                    _fig_uv.add_trace(go.Scatter(
                        x=[_uv_fmt_dia(d) for d in _df_uv_cron["dia"]],
                        y=pd.to_numeric(_df_uv_cron["qtd"], errors="coerce").fillna(0),
                        mode="lines+markers",
                        line=dict(color="#7B9BFF", width=2),
                        marker=dict(size=6, color="#7B9BFF"),
                        fill="tozeroy",
                        fillcolor="rgba(123,155,255,0.10)",
                        hovertemplate="<b>%{x}</b><br>%{y} un.<extra></extra>",
                    ))
                    _fig_uv.update_layout(
                        **_PLOTLY_LAYOUT,
                        height=260,
                        xaxis=dict(gridcolor="#2E3036", tickangle=-45, tickfont=dict(size=9)),
                        yaxis=dict(gridcolor="#2E3036", title="Unidades"),
                        showlegend=False,
                    )
                    st.plotly_chart(_fig_uv, use_container_width=True,
                                    config={"displayModeBar": False, "editable": False, "scrollZoom": False})

                    _df_uv_dias_disp = _df_uv_dias.copy()
                    _df_uv_dias_disp["dia"] = _df_uv_dias_disp["dia"].apply(_uv_fmt_dia)
                    _df_uv_dias_disp.rename(columns={"dia": "Data", "qtd": "Qtd Vendida"}, inplace=True)
                    st.dataframe(
                        _df_uv_dias_disp,
                        hide_index=True,
                        use_container_width=True,
                        height=min(400, 56 + _uv_n_dias * 35),
                        column_config={
                            "Data": st.column_config.TextColumn("Data", width="small"),
                            "Qtd Vendida": st.column_config.NumberColumn("Qtd Vendida", format="%d"),
                        },
                    )
                    st.caption(
                        f"{_uv_n_dias} dia(s) com venda entre {_uv_fmt_dia(_uv_primeiro)} "
                        f"e {_uv_fmt_dia(_uv_ultimo)} — histórico completo, sem janela de dias."
                    )

    if _dash_tab == _TAB_PENDENCIAS:
        # ── CSS da aba ──
        st.markdown("""
        <style>
        .pend-card{background:rgba(255,255,255,0.04);border:1px solid rgba(255,255,255,0.08);border-radius:16px;padding:16px;margin-bottom:16px;}
        .pend-card.alerta-amarelo{border-color:rgba(255,176,32,0.5);background:rgba(255,176,32,0.06);}
        .pend-card.alerta-vermelho{border-color:rgba(255,90,90,0.6);background:rgba(255,90,90,0.08);animation:pulse-red 2s infinite;}
        @keyframes pulse-red{0%{box-shadow:0 0 0 0 rgba(255,90,90,0.3)}70%{box-shadow:0 0 0 8px rgba(255,90,90,0)}100%{box-shadow:0 0 0 0 rgba(255,90,90,0)}}
        .badge-dias{display:inline-block;padding:4px 14px;border-radius:20px;font-size:0.8rem;font-weight:700;letter-spacing:.5px;margin-bottom:10px;}
        .badge-verde{background:rgba(76,195,138,0.15);color:var(--c-ok);border:1px solid rgba(76,195,138,0.27);}
        .badge-amarelo{background:rgba(255,176,32,0.15);color:var(--c-warn-ink);border:1px solid #FFB02044;}
        .badge-vermelho{background:rgba(255,90,90,0.15);color:var(--c-crit);border:1px solid rgba(255,90,90,0.27);}
        .pend-data{font-size:0.7rem;color:var(--c-muted);font-family:'IBM Plex Mono',monospace;margin-bottom:8px;}
        .pend-obs{background:rgba(255,255,255,0.06);border-left:3px solid var(--c-line-2);border-radius:0 8px 8px 0;padding:8px 12px;margin:10px 0 4px 0;font-size:0.85rem;color:var(--c-text-2);white-space:pre-wrap;}
        </style>
        """, unsafe_allow_html=True)

        # ── Registrar nova pendência ──
        with st.expander("➕  Registrar nova pendência", expanded=False):
            st.markdown("**📸 Fotografe ou selecione a via cega do pedido:**")
            foto = st.file_uploader(
                "Foto da via cega",
                type=["jpg", "jpeg", "png", "webp"],
                label_visibility="collapsed",
                key="pend_foto_upload",
            )
            obs_nova = st.text_area(
                "📝 Observação (opcional)",
                placeholder="Ex: Investigar endereço, cliente solicitou reagendar, aguardar contato...",
                key="pend_obs_input",
                height=80,
            )
            if foto is not None:
                img_bytes = foto.read()
                _prev_b64 = base64.b64encode(img_bytes).decode("utf-8")
                _prev_mime = foto.type or "image/jpeg"
                st.markdown(
                    f'<img src="data:{_prev_mime};base64,{_prev_b64}" '
                    f'style="width:100%;border-radius:12px;display:block;" '
                    f'alt="Prévia da via cega">',
                    unsafe_allow_html=True
                )
                st.caption("Prévia — confirme antes de salvar")
                col_ok, col_cancel = st.columns(2)
                with col_ok:
                    if st.button("✅ Salvar pendência", use_container_width=True, type="primary", key="pend_salvar"):
                        inserir_pendencia(img_bytes, obs_nova)
                        st.success("Pendência registrada! ✔")
                        st.rerun()
                with col_cancel:
                    if st.button("✖ Cancelar", use_container_width=True, key="pend_cancelar"):
                        st.rerun()

        # ── Listar pendências ──
        pendencias = listar_pendencias()

        if not pendencias:
            st.markdown("""
            <div style="text-align:center;padding:40px 20px;color:var(--c-muted);">
                <div style="font-size:2.5rem;">✅</div>
                <div>Nenhuma pendência no momento</div>
            </div>
            """, unsafe_allow_html=True)
        else:
            total_p = len(pendencias)
            vencidas_p = sum(1 for _, _, d, *_ in pendencias if _dias_desde(d) >= 3)
            c1, c2 = st.columns(2)
            c1.metric("Total pendente", total_p)
            c2.metric("⚠️ Vencidas (3d+)", vencidas_p)

            for pid, foto_b64, data_reg, obs in pendencias:
                dias = _dias_desde(data_reg)
                if dias <= 1:
                    card_class, badge_class = "pend-card", "badge-verde"
                    badge_txt = "Hoje" if dias == 0 else "1 dia"
                elif dias == 2:
                    card_class, badge_class = "pend-card alerta-amarelo", "badge-amarelo"
                    badge_txt = "⚠️ 2 dias — entregar hoje!"
                else:
                    card_class, badge_class = "pend-card alerta-vermelho", "badge-vermelho"
                    badge_txt = f"🚨 {dias} dias — VENCIDO!"

                st.markdown(f'<div class="{card_class}">', unsafe_allow_html=True)
                obs_html = f'<div class="pend-obs">📝 {_hx(obs)}</div>' if obs else ""
                st.markdown(
                    f'<span class="badge-dias {badge_class}">{badge_txt}</span>'
                    f'<div class="pend-data">Registrado em: {data_reg}</div>'
                    f'{obs_html}',
                    unsafe_allow_html=True
                )
                # Data URI em vez de st.image: não depende do media server do
                # Streamlit, evitando "not connected to a server!" quando o
                # navegador reconecta (comum no celular em segundo plano).
                if foto_b64:
                    st.markdown(
                        f'<img src="data:image/jpeg;base64,{foto_b64}" '
                        f'style="width:100%;border-radius:12px;display:block;" '
                        f'alt="Via cega do pedido">',
                        unsafe_allow_html=True
                    )
                else:
                    st.warning("Erro ao carregar imagem.")
                if st.button(f"✅ Entregue — remover", key=f"pend_del_{pid}", use_container_width=True):
                    deletar_pendencia(pid)
                    st.success("Pendência removida.")
                    st.rerun()
                st.markdown("</div>", unsafe_allow_html=True)

    if _dash_tab == _TAB_AVARIAS:
        st.markdown("""
        <style>
        .av-card{background:var(--c-surface);
                 border:1px solid var(--c-line-2);border-left:3px solid var(--c-crit);
                 border-radius:14px;padding:14px 14px 10px;margin-bottom:2px;}
        .av-card.fechada{border-left:3px solid var(--c-line-2);opacity:0.6;}
        .av-badge{display:inline-flex;align-items:center;gap:4px;
                  padding:3px 9px;border-radius:20px;font-size:10px;
                  font-weight:700;letter-spacing:.5px;
                  font-family:'IBM Plex Mono',monospace;}
        .av-aberto{background:rgba(255,90,90,0.13);color:var(--c-crit);
                   border:1px solid rgba(255,90,90,0.28);}
        .av-resolvido{background:var(--c-ok-soft);color:var(--c-ok);
                      border:1px solid rgba(76,195,138,0.3);}
        .av-tempo{font-size:10px;color:var(--c-muted);
                  font-family:'IBM Plex Mono',monospace;margin-left:auto;}
        .av-produto-nome{color:var(--c-text-2);font-size:12px;font-weight:700;
                         text-transform:uppercase;letter-spacing:.4px;
                         margin:6px 0 10px;line-height:1.35;
                         font-family:'IBM Plex Sans',sans-serif;}
        .av-stats-bar{display:grid;grid-template-columns:1fr 1fr 1fr;
                      gap:6px;border-top:1px solid var(--c-line-2);
                      padding-top:10px;margin-top:4px;}
        .av-stat-item{display:flex;flex-direction:column;gap:2px;}
        .av-stat-lbl{font-size:9px;color:var(--c-label);text-transform:uppercase;
                     letter-spacing:.8px;font-family:'IBM Plex Mono',monospace;}
        .av-stat-val{font-size:13px;font-weight:700;color:var(--c-text-2);
                     font-family:'IBM Plex Mono',monospace;}
        .av-stat-val.perdido{color:var(--c-crit);}
        .av-stat-val.baldes{color:var(--c-info);}
        .av-grid-open-label{font-size:11px;color:var(--c-label);
                             font-family:'IBM Plex Mono',monospace;
                             margin-bottom:12px;display:flex;
                             align-items:center;gap:8px;}
        .av-count-badge{background:var(--c-crit);color:#111111;font-size:10px;
                        font-weight:700;border-radius:50%;width:20px;height:20px;
                        display:inline-flex;align-items:center;justify-content:center;
                        font-family:'IBM Plex Mono',monospace;}
        /* Compacta espaçamentos internos da aba Avarias */
        div[data-testid="stVerticalBlock"] div[data-testid="stExpander"]{margin-bottom:4px;}
        div[data-testid="stExpander"] summary{padding:6px 12px;}
        iframe[title="streamlit_components.v1.html.html"]{display:block;}
        iframe[title="st.iframe"]{display:block;}
        </style>
        """, unsafe_allow_html=True)

        _log_av_all = listar_log_avarias()

        def _render_hist_avaria(_aid: int, inline: bool = False):
            _ev = _log_av_all.get(int(_aid), [])
            if not _ev:
                return
            # inline: dentro de outro expander (o Streamlit não deixa aninhar expanders)
            with (st.container() if inline else st.expander(f"Histórico ({len(_ev)})")):
                st.markdown(
                    "".join(
                        f'<div style="font-size:11px;color:var(--c-text-2);'
                        f'font-family:\'IBM Plex Mono\',monospace;line-height:1.55;">'
                        f'{_hx(_fmt_log_avaria(_e))}</div>'
                        for _e in reversed(_ev[-40:])
                    ),
                    unsafe_allow_html=True,
                )

        # ── Registrar nova avaria ──
        with st.expander("➕ Registrar nova avaria", expanded=False):
            df_estoque_av = get_current_stock()
            if df_estoque_av.empty:
                st.info("Nenhum produto no estoque para selecionar.")
            else:
                busca_av = st.text_input("🔍 Buscar produto", placeholder="Nome ou código...", key="av_busca")
                df_filtrado_av = df_estoque_av
                if busca_av:
                    df_filtrado_av = df_estoque_av[
                        df_estoque_av["produto"].str.contains(busca_av, case=False, na=False, regex=False)
                        | df_estoque_av["codigo"].str.contains(busca_av, case=False, na=False, regex=False)
                    ]

                if df_filtrado_av.empty:
                    st.warning("Nenhum produto encontrado.")
                else:
                    opcoes = [f"{r['codigo']} — {r['produto']}" for _, r in df_filtrado_av.iterrows()]
                    sel = st.selectbox("Produto avariado", opcoes, key="av_produto_sel")
                    idx_sel = opcoes.index(sel)
                    row_sel = df_filtrado_av.iloc[idx_sel]

                    col_av1, col_av2, col_av3 = st.columns([2, 2, 1])
                    with col_av1:
                        qtd_av = st.number_input(
                            f"Qtd avariada ({_unidade_fisica(row_sel['produto'], 2)})", min_value=1,
                            max_value=int(row_sel["qtd_sistema"]) if int(row_sel["qtd_sistema"]) > 0 else 9999,
                            value=1, step=1, key="av_qtd"
                        )
                    with col_av2:
                        cont_av = st.number_input(
                            "Conteúdo restante (opcional)", min_value=0.0, max_value=100000.0,
                            value=None, step=0.1, format="%.1f", placeholder="a medir",
                            key="av_conteudo",
                            help="Total que ainda tem nas embalagens avariadas (não por balde)."
                        )
                    with col_av3:
                        _unid_sug = _unidade_conteudo_sugerida(row_sel["produto"])
                        unid_av = st.selectbox(
                            "Unid.", _UNIDADES_CONTEUDO,
                            index=_UNIDADES_CONTEUDO.index(_unid_sug),
                            key=f"av_unid_{row_sel['codigo']}",
                        )

                    motivo_av = st.text_area(
                        "Motivo / descrição", placeholder="Ex: balde furado, galão aberto, vazamento...",
                        key="av_motivo", height=80
                    )

                    if st.button("🔴 Registrar Avaria", type="primary", key="av_registrar"):
                        if not motivo_av.strip():
                            st.error("Descreva o motivo da avaria.")
                        else:
                            ok_av = registrar_avaria(
                                row_sel["codigo"], row_sel["produto"],
                                int(qtd_av), motivo_av.strip(),
                                conteudo=cont_av, unidade=unid_av,
                            )
                            if ok_av:
                                st.success(f"✅ Avaria registrada: {row_sel['produto']} ({int(qtd_av)} un)")
                                st.rerun()

        df_av = listar_avarias(apenas_abertas=True)

        if df_av.empty:
            st.markdown("""
            <div style="text-align:center;padding:40px 20px;color:var(--c-muted);">
                <div style="font-size:2.5rem;">✅</div>
                <div>Nenhuma avaria registrada</div>
            </div>
            """, unsafe_allow_html=True)
        else:
            st.markdown(
                f'<div class="av-grid-open-label">'
                f'Avarias abertas <span class="av-count-badge">{len(df_av)}</span>'
                f'</div>',
                unsafe_allow_html=True
            )

            import iframe_compat as _cv1

            _lightbox_js = (
                '<script>'
                'function openAvLightbox(el){'
                '  var img=el.querySelector("img");if(!img)return;'
                '  var src=img.src;'
                '  var pd=window.parent.document;'
                '  var old=pd.getElementById("av-lb-global");'
                '  if(old)old.parentNode.removeChild(old);'
                '  var lb=pd.createElement("div");'
                '  lb.id="av-lb-global";'
                '  lb.style.cssText="position:fixed;inset:0;background:rgba(0,0,0,0.92);'
                'z-index:99999;display:flex;align-items:center;justify-content:center;'
                'cursor:zoom-out;";'
                '  lb.onclick=function(){pd.body.removeChild(lb);};'
                '  var li=pd.createElement("img");'
                '  li.src=src;'
                '  li.style.cssText="width:90vw;height:90vh;border-radius:12px;'
                'box-shadow:0 20px 60px rgba(0,0,0,0.7);object-fit:contain;";'
                '  li.onclick=function(e){e.stopPropagation();pd.body.removeChild(lb);};'
                '  lb.appendChild(li);'
                '  pd.body.appendChild(lb);'
                '}'
                '</script>'
            )

            av_list = list(df_av.iterrows())
            for pair_start in range(0, len(av_list), 2):
                pair = av_list[pair_start:pair_start + 2]
                grid_cols = st.columns(2, gap="medium")

                for col_idx, (_, av) in enumerate(pair):
                    with grid_cols[col_idx]:
                        is_aberta = av["status"] == "aberto"
                        av_id = int(av["id"])
                        badge_cls = "av-aberto" if is_aberta else "av-resolvido"
                        badge_txt = "⚠ ABERTA" if is_aberta else "✅ RESOLVIDA"
                        card_cls = "av-card" if is_aberta else "av-card fechada"

                        try:
                            dt_reg = datetime.strptime(av["registrado_em"], "%Y-%m-%d %H:%M:%S")
                            dias_av = (datetime.now(tz=_BRT).replace(tzinfo=None) - dt_reg).days
                            tempo_av = "hoje" if dias_av == 0 else ("ontem" if dias_av == 1 else f"{dias_av}d atrás")
                        except Exception:
                            tempo_av = av["registrado_em"]

                        fotos_av = listar_fotos_avaria(av_id)

                        # ── Card header HTML ───────────────────────────────
                        st.markdown(
                            f'<div class="{card_cls}">'
                            f'<div style="display:flex;align-items:center;gap:8px;margin-bottom:6px;">'
                            f'<span class="av-badge {badge_cls}">{badge_txt}</span>'
                            f'<span class="av-tempo">{tempo_av}</span>'
                            f'</div>'
                            f'<p class="av-produto-nome">{_hx(av["produto"])}</p>'
                            f'</div>',
                            unsafe_allow_html=True
                        )

                        # ── Galões SVG + Fotos ─────────────────────────────
                        _foto_cards_html = "".join(
                            f'<div onclick="openAvLightbox(this)" '
                            f'style="display:flex;flex-direction:column;align-items:center;'
                            f'min-width:80px;max-width:80px;height:100px;border-radius:10px;'
                            f'overflow:hidden;border:1px solid var(--c-line-2);'
                            f'flex-shrink:0;background:rgba(0,0,0,0.25);cursor:zoom-in;">'
                            f'<img src="data:image/jpeg;base64,{f["foto_base64"]}" '
                            f'style="width:80px;height:80px;object-fit:cover;pointer-events:none;">'
                            f'<div style="font-size:8px;color:var(--c-label);padding:3px 0;'
                            f'letter-spacing:0.5px;font-family:monospace;pointer-events:none;">'
                            f'Foto {i+1}</div>'
                            f'</div>'
                            for i, f in enumerate(fotos_av)
                        )

                        if _foto_cards_html:
                            _fotos_container = (
                                _lightbox_js
                                + '<div style="display:flex;flex-wrap:wrap;gap:8px;'
                                'align-items:flex-end;padding:4px 0 8px;">'
                                + _foto_cards_html
                                + '</div>'
                            )
                            _cv1.html(_fotos_container, height=120, scrolling=False)

                        # ── Quantidade + conteúdo restante ─────────────────
                        _qtd_av = int(av.get("qtd_avariada") or 0)
                        st.markdown(
                            f'<div class="av-stats-bar" style="grid-template-columns:1fr 1fr;">'
                            f'<div class="av-stat-item">'
                            f'<span class="av-stat-lbl">Quantidade</span>'
                            f'<span class="av-stat-val baldes">{_qtd_av} {_unidade_fisica(av["produto"], _qtd_av)}</span>'
                            f'</div>'
                            f'<div class="av-stat-item">'
                            f'<span class="av-stat-lbl">Conteúdo</span>'
                            f'<span class="av-stat-val">'
                            f'{_fmt_conteudo(av.get("conteudo_restante"), av.get("unidade_conteudo"))}</span>'
                            f'</div>'
                            f'</div>',
                            unsafe_allow_html=True
                        )

                        if not is_aberta and av.get("resolvido_em"):
                            st.markdown(
                                f'<div style="color:var(--c-ok);font-size:0.65rem;margin-top:6px;">'
                                f'✅ Resolvido em: {av["resolvido_em"]}</div>',
                                unsafe_allow_html=True
                            )
                            if av.get("obs_resolucao"):
                                st.markdown(
                                    f'<div style="color:var(--c-text-2);font-size:0.65rem;">'
                                    f'📝 {_hx(av["obs_resolucao"])}</div>',
                                    unsafe_allow_html=True
                                )

                        _render_hist_avaria(av_id)

                        # ── Chave versionada de foto ───────────────────────
                        _foto_ver_key = f"av_foto_ver_{av_id}"
                        _foto_up_key = f"av_foto_{av_id}_{st.session_state.get(_foto_ver_key, 0)}"

                        # ── Edição protegida por senha ─────────────────────
                        _edit_key = f"av_editando_{av_id}"
                        _is_editing = st.session_state.get(_edit_key, False)

                        if _is_editing:
                            st.markdown(
                                '<div style="font-size:11px;color:var(--c-ok);margin-bottom:4px;">'
                                '🔓 Modo de edição ativo</div>',
                                unsafe_allow_html=True
                            )
                            # Editar quantidade, motivo e conteúdo restante
                            _c_atual = av.get("conteudo_restante")
                            _c_atual = None if _c_atual is None or pd.isna(_c_atual) else float(_c_atual)
                            _u_atual = av.get("unidade_conteudo") or _unidade_conteudo_sugerida(av["produto"])
                            _ec1, _ec2, _ec3 = st.columns([2, 2, 1])
                            with _ec1:
                                _e_qtd = st.number_input(
                                    f"Quantidade ({_unidade_fisica(av['produto'], 2)})", min_value=1,
                                    max_value=9999, value=max(1, int(av.get("qtd_avariada") or 1)),
                                    step=1, key=f"av_eqtd_{av_id}")
                            with _ec2:
                                _e_cont = st.number_input(
                                    "Conteúdo restante", min_value=0.0, max_value=100000.0,
                                    value=_c_atual, step=0.1, format="%.1f", placeholder="a medir",
                                    key=f"av_econt_{av_id}")
                            with _ec3:
                                _e_unid = st.selectbox(
                                    "Unid.", _UNIDADES_CONTEUDO,
                                    index=_UNIDADES_CONTEUDO.index(_u_atual) if _u_atual in _UNIDADES_CONTEUDO else 0,
                                    key=f"av_eunid_{av_id}")
                            _e_mot = st.text_input("Motivo", value=str(av.get("motivo") or ""),
                                                   max_chars=300, key=f"av_emot_{av_id}")
                            if st.button("💾 Salvar", key=f"av_esalvar_{av_id}", use_container_width=True):
                                if not _e_mot.strip():
                                    st.error("Descreva o motivo da avaria.")
                                elif editar_avaria_app(av_id, int(_e_qtd), " ".join(_e_mot.split()),
                                                       _e_cont, _e_unid):
                                    st.rerun()

                            if fotos_av:
                                st.markdown(
                                    '<div style="font-size:10px;color:var(--c-muted);'
                                    'margin:8px 0 4px;">🗑️ Remover fotos</div>',
                                    unsafe_allow_html=True
                                )
                                _del_cols = st.columns(len(fotos_av))
                                for i, f in enumerate(fotos_av):
                                    with _del_cols[i]:
                                        if st.button(f"✕ foto {i+1}", key=f"av_delfoto_{f['id']}",
                                                     use_container_width=True):
                                            remover_foto_item(f["id"])
                                            st.rerun()

                            st.markdown("<div style='margin-top:6px;'></div>", unsafe_allow_html=True)
                            if is_aberta:
                                _obs_res = st.text_input(
                                    "Observação da resolução (opcional)",
                                    key=f"av_obs_{av_id}", max_chars=300,
                                    placeholder="Ex.: devolvido ao fornecedor, descartado...",
                                )
                            else:
                                _obs_res = ""
                            col_res, col_del, col_close = st.columns([1, 1, 1])
                            with col_res:
                                if is_aberta and st.button("✅ Resolver", key=f"av_res_{av_id}",
                                                            use_container_width=True):
                                    resolver_avaria(av_id, _obs_res)
                                    st.rerun()
                            with col_del:
                                if st.button("🗑️ Excluir", key=f"av_del_{av_id}",
                                             use_container_width=True):
                                    deletar_avaria(av_id)
                                    st.rerun()
                            with col_close:
                                if st.button("🔒 Fechar", key=f"av_close_{av_id}",
                                             use_container_width=True):
                                    st.session_state[_edit_key] = False
                                    st.rerun()
                        else:
                            with st.expander("🔒"):
                                _foto_up = st.file_uploader(
                                    "Foto da avaria",
                                    type=["jpg", "jpeg", "png", "webp"],
                                    label_visibility="collapsed",
                                    key=_foto_up_key,
                                )
                                if _foto_up is not None:
                                    if adicionar_foto_avaria(av_id, _foto_up.read()):
                                        st.session_state[_foto_ver_key] = (
                                            st.session_state.get(_foto_ver_key, 0) + 1
                                        )
                                        st.success("Foto salva! ✔")
                                        st.rerun()
                                st.divider()
                                _senha_input = st.text_input(
                                    "Senha", type="password",
                                    key=f"av_senha_{av_id}",
                                    placeholder="Digite a senha para editar"
                                )
                                if st.button("Confirmar", key=f"av_auth_{av_id}", type="primary"):
                                    if _senha_confere(_senha_input, EDIT_PASSWORD):
                                        st.session_state[_edit_key] = True
                                        st.rerun()
                                    else:
                                        st.error("❌ Senha incorreta")

                st.markdown("<div style='margin-bottom:8px;'></div>", unsafe_allow_html=True)

        # ── Resolvidas (só leitura) ──
        df_av_res = listar_avarias(apenas_resolvidas=True)
        if not df_av_res.empty:
            with st.expander(f"✅ Avarias resolvidas ({len(df_av_res)})", expanded=False):
                for _, avr in df_av_res.head(30).iterrows():
                    _obs_r = str(avr.get("obs_resolucao") or "")
                    st.markdown(
                        f'<div class="av-card fechada" style="padding:10px 12px 8px;">'
                        f'<div style="display:flex;align-items:center;gap:8px;">'
                        f'<span class="av-badge av-resolvido">✅ RESOLVIDA</span>'
                        f'<span class="av-tempo">{_hx(avr.get("resolvido_em") or "")}</span>'
                        f'</div>'
                        f'<p class="av-produto-nome" style="margin:6px 0 4px;">'
                        f'{_hx(avr["produto"])} · {int(avr.get("qtd_avariada") or 0)} '
                        f'{_unidade_fisica(avr["produto"], int(avr.get("qtd_avariada") or 0))} · '
                        f'{_fmt_conteudo(avr.get("conteudo_restante"), avr.get("unidade_conteudo"))}</p>'
                        f'<div style="font-size:11px;color:var(--c-label);">{_hx(avr.get("motivo") or "")}</div>'
                        + (f'<div style="font-size:11px;color:var(--c-text-2);margin-top:4px;">📝 {_hx(_obs_r)}</div>'
                           if _obs_r else "")
                        + '</div>',
                        unsafe_allow_html=True,
                    )
                    _render_hist_avaria(int(avr["id"]), inline=True)
                if len(df_av_res) > 30:
                    st.caption(f"Mostrando as 30 mais recentes de {len(df_av_res)}.")

    if _dash_tab == _TAB_AGENDA:
        import iframe_compat as components
        import calendar as _cal
        import json as _json

        # ── Coleta de eventos do próprio banco ──────────────────────────────
        hoje = datetime.now(tz=_BRT)
        ano, mes = hoje.year, hoje.month

        _MESES = ["", "Janeiro","Fevereiro","Março","Abril","Maio","Junho",
                  "Julho","Agosto","Setembro","Outubro","Novembro","Dezembro"]

        eventos = {}  # dia (int) -> list of (label, tipo)

        def _add_ev(dia, label, tipo="ok"):
            if 1 <= dia <= 31:
                eventos.setdefault(dia, []).append((label, tipo))

        hoje_date = hoje.date()  # usado para bloquear dias futuros

        # Avarias abertas
        try:
            df_av_ag = listar_avarias(apenas_abertas=True)
            for _, av in df_av_ag.iterrows():
                try:
                    dt = datetime.strptime(av["registrado_em"], "%Y-%m-%d %H:%M:%S")
                    if dt.year == ano and dt.month == mes and dt.date() <= hoje_date:
                        _add_ev(dt.day, f"Avaria: {av['produto']}", "alerta")
                except Exception:
                    pass
        except Exception:
            pass

        # Reposições pendentes
        try:
            for _, rep in df_reposicao.iterrows():
                try:
                    dt = datetime.strptime(rep["criado_em"], "%Y-%m-%d %H:%M:%S")
                    if dt.year == ano and dt.month == mes and dt.date() <= hoje_date:
                        _add_ev(dt.day, f"Repor: {rep['produto']}", "aviso")
                except Exception:
                    pass
        except Exception:
            pass

        # Histórico de uploads
        try:
            df_hist_ag = get_historico_uploads()
            for _, h in df_hist_ag.iterrows():
                try:
                    dt = datetime.strptime(h["data"], "%Y-%m-%d %H:%M:%S")
                    if dt.year == ano and dt.month == mes and dt.date() <= hoje_date:
                        _add_ev(dt.day, f"Upload: {h['arquivo']}", "info")
                except Exception:
                    pass
        except Exception:
            pass

        # Divergências
        if n_falta > 0 or n_sobra > 0:
            _add_ev(hoje.day, f"{n_falta} faltas / {n_sobra} sobras", "alerta" if n_falta > 0 else "aviso")

        # ── Serializar eventos para JSON (para o JS) ─────────────────────────
        eventos_js = {}
        for dia, evs in eventos.items():
            eventos_js[str(dia)] = [{"label": label, "tipo": tipo} for label, tipo in evs]
        eventos_json = _json.dumps(eventos_js)

        # ── Dados do calendário ──────────────────────────────────────────────
        primeiro_dia_semana, total_dias = _cal.monthrange(ano, mes)
        primeiro_dia_semana = (primeiro_dia_semana + 1) % 7  # Sunday=0
        nome_mes = _MESES[mes]
        hoje_dia = hoje.day

        # ── Estado: dia selecionado ──────────────────────────────────────────
        if "agenda_dia_sel" not in st.session_state:
            st.session_state["agenda_dia_sel"] = hoje_dia

        # ── Componente HTML interativo ───────────────────────────────────────
        cal_html = f"""
<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<link href="https://fonts.googleapis.com/css2?family=IBM+Plex+Sans:wght@400;500;600;700&family=IBM+Plex+Mono:wght@400;500;600;700&display=swap" rel="stylesheet">
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  body {{
    background: transparent;
    font-family: 'IBM Plex Sans', sans-serif;
    color: var(--c-text);
  }}
  .wrap {{
    display: flex;
    gap: 20px;
    align-items: flex-start;
    flex-wrap: wrap;
    padding: 4px 2px 8px 2px;
  }}
  /* ── Calendário ── */
  .cal-glass {{
    background: var(--c-surface);
    border: none;
    border-radius: 18px;
    padding: 20px 18px 16px 18px;
    min-width: 290px;
    max-width: 320px;
    box-shadow: 0 8px 32px rgba(0,0,0,0.10);
  }}
  .cal-header {{
    display: flex;
    justify-content: center;
    align-items: center;
    margin-bottom: 14px;
  }}
  .cal-month {{
    font-weight: 700;
    font-size: 1.05rem;
    color: var(--c-text);
    letter-spacing: .5px;
  }}
  .cal-grid {{
    display: grid;
    grid-template-columns: repeat(7, 1fr);
    gap: 3px;
    text-align: center;
  }}
  .cal-dow {{
    font-family: 'IBM Plex Mono', monospace;
    font-size: 0.52rem;
    color: var(--c-text-2);
    text-transform: uppercase;
    letter-spacing: 1px;
    padding-bottom: 7px;
    border-bottom: 1px solid rgba(255,255,255,0.05);
    margin-bottom: 3px;
  }}
  .cal-day {{
    font-size: 0.82rem;
    color: var(--c-text);
    padding: 5px 2px;
    border-radius: 50%;
    cursor: pointer;
    position: relative;
    transition: background .15s, color .15s, transform .1s;
    line-height: 1.2;
    user-select: none;
    width: 32px;
    height: 32px;
    display: flex;
    flex-direction: column;
    align-items: center;
    justify-content: center;
    margin: 0 auto;
  }}
  .cal-day:not(.empty):hover {{
    background: rgba(76,195,138,0.15);
    color: var(--c-ok);
    transform: scale(1.12);
  }}
  .cal-day.empty {{ color: transparent; cursor: default; pointer-events: none; }}
  .cal-day.today {{
    background: var(--c-text);
    color: var(--c-bg);
    font-weight: 900;
  }}
  .cal-day.today:hover {{
    background: var(--c-text-2);
    color: var(--c-bg);
  }}
  .cal-day.selected {{
    background: rgba(76,195,138,0.25);
    color: var(--c-ok);
    border: 1.5px solid var(--c-ok);
    font-weight: 700;
  }}
  .cal-day.today.selected {{
    background: var(--c-ok);
    color: var(--c-bg);
    border: none;
  }}
  .cal-day.weekend {{ color: var(--c-muted); }}
  .cal-day.weekend:hover {{ color: var(--c-ok); }}
  /* pontos de evento */
  .dot {{
    width: 4px;
    height: 4px;
    border-radius: 50%;
    margin-top: 2px;
  }}
  .dot-ok    {{ background: var(--c-ok); }}
  .dot-aviso {{ background: var(--c-warn); }}
  .dot-alerta{{ background: var(--c-crit); }}
  .dot-info  {{ background: var(--c-info); }}

  /* ── Lista de Eventos ── */
  .ev-list {{
    flex: 1;
    min-width: 220px;
    max-width: 500px;
    display: flex;
    flex-direction: column;
  }}
  .ev-title {{
    font-weight: 700;
    font-size: 0.8rem;
    color: var(--c-text-2);
    text-transform: uppercase;
    letter-spacing: 1.5px;
    margin-bottom: 10px;
    flex-shrink: 0;
  }}
  .ev-scroll {{
    overflow-y: auto;
    max-height: 340px;
    padding-right: 6px;
    scrollbar-width: thin;
    scrollbar-color: rgba(76,195,138,0.3) transparent;
  }}
  .ev-scroll::-webkit-scrollbar {{ width: 4px; }}
  .ev-scroll::-webkit-scrollbar-track {{ background: transparent; }}
  .ev-scroll::-webkit-scrollbar-thumb {{ background: rgba(76,195,138,0.35); border-radius: 4px; }}
  .ev-empty {{
    color: var(--c-faint);
    font-size: 0.78rem;
    padding: 10px 0;
  }}
  .ev-item {{
    background: var(--c-surface-2);
    border-left: 3px solid var(--c-ok);
    border-radius: 0 10px 10px 0;
    padding: 8px 12px;
    margin-bottom: 7px;
    display: flex;
    flex-direction: column;
    gap: 2px;
    animation: fadeIn .2s ease;
  }}
  @keyframes fadeIn {{ from {{ opacity:0; transform:translateY(4px) }} to {{ opacity:1; transform:translateY(0) }} }}
  .ev-item.alerta {{ border-left-color: var(--c-crit); }}
  .ev-item.aviso  {{ border-left-color: var(--c-warn); }}
  .ev-item.info   {{ border-left-color: var(--c-info); }}
  .ev-item-title  {{ font-size: 0.78rem; color: var(--c-text); font-weight: 600; white-space: normal; word-break: break-word; }}
  .ev-item-sub    {{ font-size: 0.62rem; color: var(--c-muted); font-family: 'IBM Plex Mono', monospace; }}
</style>
</head>
<body>
<div class="wrap">
  <!-- Calendário -->
  <div class="cal-glass">
    <div class="cal-header">
      <span class="cal-month">{nome_mes} {ano}</span>
    </div>
    <div class="cal-grid" id="cal-grid">
      <!-- gerado por JS -->
    </div>
  </div>

  <!-- Lista de eventos -->
  <div class="ev-list">
    <div class="ev-title" id="ev-title">Eventos do mês</div>
    <div class="ev-scroll" id="ev-body"><!-- gerado por JS --></div>
  </div>
</div>

<script>
  const EVENTOS = {eventos_json};
  const TOTAL_DIAS = {total_dias};
  const PRIMEIRO_DIA = {primeiro_dia_semana};
  const HOJE = {hoje_dia};
  const MES = {mes};
  const ANO = {ano};
  const MESES_PT = ["","Janeiro","Fevereiro","Março","Abril","Maio","Junho",
                    "Julho","Agosto","Setembro","Outubro","Novembro","Dezembro"];

  let diaSel = HOJE;

  function tipoMaisPrioritario(tipos) {{
    if (tipos.includes('alerta')) return 'alerta';
    if (tipos.includes('aviso'))  return 'aviso';
    if (tipos.includes('info'))   return 'info';
    return 'ok';
  }}

  function renderCalendario() {{
    const grid = document.getElementById('cal-grid');
    grid.innerHTML = '';

    // Cabeçalho dias
    ['D','S','T','Q','Q','S','S'].forEach(d => {{
      const el = document.createElement('div');
      el.className = 'cal-dow';
      el.textContent = d;
      grid.appendChild(el);
    }});

    // Células vazias
    for (let i = 0; i < PRIMEIRO_DIA; i++) {{
      const el = document.createElement('div');
      el.className = 'cal-day empty';
      grid.appendChild(el);
    }}

    // Dias
    for (let d = 1; d <= TOTAL_DIAS; d++) {{
      const el = document.createElement('div');
      const evs = EVENTOS[String(d)] || [];
      const tipos = evs.map(e => e.tipo);
      const diaSemana = (PRIMEIRO_DIA + d - 1) % 7;

      let cls = 'cal-day';
      if (d === HOJE)   cls += ' today';
      else if (diaSemana === 0 || diaSemana === 6) cls += ' weekend';
      if (d === diaSel) cls += ' selected';

      el.className = cls;

      // Número
      const num = document.createElement('span');
      num.textContent = d;
      el.appendChild(num);

      // Ponto de evento
      if (evs.length > 0) {{
        const tip = tipoMaisPrioritario(tipos);
        const dot = document.createElement('div');
        dot.className = 'dot dot-' + tip;
        el.appendChild(dot);
      }}

      el.addEventListener('click', () => {{
        diaSel = d;
        renderCalendario();
        renderEventos();
      }});

      grid.appendChild(el);
    }}
  }}

  function renderEventos() {{
    const body = document.getElementById('ev-body');
    const title = document.getElementById('ev-title');

    const evsDia = EVENTOS[String(diaSel)] || [];
    const todosMes = [];
    Object.keys(EVENTOS).sort((a,b)=>parseInt(a)-parseInt(b)).forEach(dia => {{
      EVENTOS[dia].forEach(ev => todosMes.push({{dia: parseInt(dia), ...ev}}));
    }});

    // Se há dia selecionado, mostra só os eventos daquele dia (ou vazio)
    // Sem dia selecionado, mostra resumo do mês
    let lista;
    if (diaSel !== null) {{
      lista = evsDia.map(ev => ({{dia: diaSel, ...ev}}));
      title.textContent = evsDia.length > 0
        ? `Dia ${{String(diaSel).padStart(2,'0')}}/${{String(MES).padStart(2,'0')}}/${{ANO}}`
        : `Sem eventos em ${{String(diaSel).padStart(2,'0')}}/${{String(MES).padStart(2,'0')}}`;
    }} else {{
      lista = todosMes.slice(0, 12);
      title.textContent = 'Eventos do mês';
    }}

    body.innerHTML = '';

    if (lista.length === 0) {{
      const msg = diaSel !== null
        ? 'Nenhum evento neste dia.'
        : 'Nenhum evento registrado este mês.';
      body.innerHTML = `<div class="ev-empty">${{msg}}</div>`;
      return;
    }}

    lista.forEach(ev => {{
      const item = document.createElement('div');
      item.className = 'ev-item ' + (ev.tipo !== 'ok' ? ev.tipo : '');
      item.innerHTML = `
        <span class="ev-item-title">${{ev.label}}</span>
        <span class="ev-item-sub">${{String(ev.dia).padStart(2,'0')}}/${{String(MES).padStart(2,'0')}}/${{ANO}}</span>
      `;
      body.appendChild(item);
    }});
  }}

  renderCalendario();
  renderEventos();
</script>
</body>
</html>
"""

        components.html(cal_html, height=480, scrolling=False)

        # ── Legenda ──────────────────────────────────────────────────────────
        st.markdown(
            '<div style="display:flex;gap:18px;flex-wrap:wrap;margin-top:6px;padding-left:2px;">'
            '<span style="font-size:0.65rem;color:var(--c-muted);">🟢 Upload &nbsp; 🟡 Reposição &nbsp; 🔴 Avaria &nbsp; 🔵 Info</span>'
            '</div>',
            unsafe_allow_html=True
        )

        # ── Histórico de Divergências ────────────────────────────────────────
        st.markdown("---")
        st.markdown("### 📋 Histórico de Divergências")

        df_hist = get_historico_divergencias()

        if df_hist.empty:
            st.info("Nenhuma divergência registrada ainda.")
        else:
            # ── CSS da tabela ────────────────────────────────────────────────
            st.markdown("""
            <style>
            .hdiv-table{width:100%;border-collapse:collapse;font-size:0.82rem;}
            .hdiv-table th{background:var(--c-surface);color:var(--c-muted);font-size:0.65rem;font-weight:700;
                text-transform:uppercase;letter-spacing:1px;padding:8px 12px;text-align:left;
                border-bottom:2px solid var(--c-line);}
            .hdiv-table td{padding:8px 12px;border-bottom:1px solid var(--c-line);color:var(--c-text);vertical-align:middle;}
            .hdiv-table tr:hover td{background:rgba(255,255,255,0.02);}
            .hdiv-falta{color:var(--c-crit);font-weight:700;font-family:monospace;}
            .hdiv-sobra{color:var(--c-teal);font-weight:700;font-family:monospace;}
            .hdiv-badge-falta{display:inline-block;padding:2px 8px;border-radius:20px;font-size:0.65rem;font-weight:700;
                background:rgba(255,90,90,0.12);color:var(--c-crit);border:1px solid rgba(255,90,90,0.3);}
            .hdiv-badge-sobra{display:inline-block;padding:2px 8px;border-radius:20px;font-size:0.65rem;font-weight:700;
                background:rgba(60,207,191,0.12);color:var(--c-teal);border:1px solid rgba(60,207,191,0.3);}
            .hdiv-cod{font-family:monospace;font-size:0.75rem;color:var(--c-text-2);}
            </style>
            """, unsafe_allow_html=True)

            # ── Cabeçalho com contagem e botão limpar ────────────────────────
            hd_col1, hd_col2 = st.columns([3, 1])
            with hd_col1:
                st.caption(f"{len(df_hist)} registro(s) no histórico")
            with hd_col2:
                if st.button("🗑️ Limpar tudo", key="hist_btn_limpar_tudo", type="secondary"):
                    st.session_state["hist_limpar_tudo"] = True

            # ── Confirmação de "limpar tudo" com senha ────────────────────────
            if st.session_state.get("hist_limpar_tudo"):
                with st.container():
                    st.warning("⚠️ Isso apagará **todo** o histórico de divergências. Confirme a senha:")
                    lc1, lc2, lc3 = st.columns([2, 1, 1])
                    with lc1:
                        senha_lt = st.text_input("Senha", type="password", key="hist_senha_limpar", label_visibility="collapsed", placeholder="🔑 Senha para confirmar")
                    with lc2:
                        if st.button("Confirmar", key="hist_confirmar_limpar", type="primary"):
                            if _senha_confere(senha_lt, _SENHA_HISTORICO):
                                apagar_todo_historico_divergencias()
                                st.session_state.pop("hist_limpar_tudo", None)
                                st.session_state.pop("hist_senha_limpar", None)
                                st.success("✅ Histórico apagado.")
                                st.rerun()
                            else:
                                st.error("❌ Senha incorreta.")
                    with lc3:
                        if st.button("Cancelar", key="hist_cancelar_limpar"):
                            st.session_state.pop("hist_limpar_tudo", None)
                            st.rerun()

            # ── Tabela ────────────────────────────────────────────────────────
            rows_html = ""
            for _, hr in df_hist.iterrows():
                sinal = "▼" if hr["delta"] < 0 else "▲"
                cls_delta = "hdiv-falta" if hr["delta"] < 0 else "hdiv-sobra"
                cls_badge = "hdiv-badge-falta" if hr["status"] == "falta" else "hdiv-badge-sobra"
                status_label = "Falta" if hr["status"] == "falta" else "Sobra"
                coop = str(hr["cooperado"]) if hr["cooperado"] else "—"
                try:
                    data_fmt = datetime.strptime(str(hr["criado_em"]), "%Y-%m-%d %H:%M:%S").strftime("%d/%m/%Y %H:%M")
                except Exception:
                    data_fmt = str(hr["criado_em"])
                rows_html += (
                    f'<tr>'
                    f'<td><span class="hdiv-cod">{hr["codigo"]}</span></td>'
                    f'<td>{hr["produto"]}</td>'
                    f'<td style="color:var(--c-muted);">{hr["categoria"]}</td>'
                    f'<td>{coop}</td>'
                    f'<td><span class="{cls_delta}">{sinal}{abs(int(hr["delta"]))}</span></td>'
                    f'<td><span class="{cls_badge}">{status_label}</span></td>'
                    f'<td style="color:var(--c-faint);font-size:0.75rem;font-family:monospace;">{data_fmt}</td>'
                    f'</tr>'
                )

            st.markdown(
                f'<div style="overflow-x:auto;border-radius:12px;border:1px solid var(--c-line);">'
                f'<table class="hdiv-table">'
                f'<thead><tr>'
                f'<th>Código</th><th>Produto</th><th>Categoria</th>'
                f'<th>Cooperado</th><th>Delta</th><th>Status</th><th>Data</th>'
                f'</tr></thead>'
                f'<tbody>{rows_html}</tbody>'
                f'</table></div>',
                unsafe_allow_html=True
            )

    @st.fragment
    def _aba_contagem():
        st.markdown("""
        <style>
        .ct-card{background:var(--c-surface-2);border:1px solid transparent;border-radius:12px;padding:10px 14px;margin-bottom:6px;}
        .ct-card.certa{background:rgba(76,195,138,0.06);border-color:rgba(76,195,138,0.25);}
        .ct-card.divergencia{background:rgba(255,90,90,0.06);border-color:rgba(255,90,90,0.25);}
        .ct-badge{display:inline-block;padding:2px 10px;border-radius:20px;font-size:0.68rem;font-weight:700;letter-spacing:.5px;}
        .ct-certa{background:rgba(76,195,138,0.15);color:var(--c-ok);border:1px solid rgba(76,195,138,0.27);}
        .ct-divergencia{background:rgba(255,90,90,0.15);color:var(--c-crit);border:1px solid rgba(255,90,90,0.27);}
        .ct-pendente{background:rgba(255,255,255,0.15);color:var(--c-text-2);border:1px solid rgba(142,144,150,0.27);}
        .ct-cat-header{font-size:0.72rem;font-weight:700;text-transform:uppercase;letter-spacing:1.5px;color:var(--c-muted);margin:12px 0 4px;padding:0 2px;}
        .ct-nome{font-weight:600;font-size:0.88rem;color:var(--c-text);}
        .ct-qty{font-family:'IBM Plex Mono',monospace;font-size:0.82rem;color:var(--c-text-2);margin-left:8px;}
        .ct-motivo{font-size:0.7rem;color:var(--c-text-2);margin-top:3px;}
        </style>
        """, unsafe_allow_html=True)

        df_ct = get_contagem_itens()

        if df_ct.empty:
            st.info("Nenhuma contagem disponível. Faça o upload de uma planilha PARCIAL para iniciar a contagem.")
        else:
            n_total = len(df_ct)
            n_certas = int((df_ct["status"] == "certa").sum())
            n_divs = int((df_ct["status"] == "divergencia").sum())
            n_pend = int((df_ct["status"] == "pendente").sum())

            hdr_col, btn_col = st.columns([5, 1])
            with hdr_col:
                st.markdown(f"""
                <div class="stat-row">
                    <div class="stat-card"><div class="stat-value">{n_total}</div><div class="stat-label">Total</div></div>
                    <div class="stat-card"><div class="stat-value">{n_certas}</div><div class="stat-label">Certas</div></div>
                    <div class="stat-card"><div class="stat-value red">{n_divs}</div><div class="stat-label">Divergências</div></div>
                    <div class="stat-card"><div class="stat-value amber">{n_pend}</div><div class="stat-label">Pendentes</div></div>
                </div>
                """, unsafe_allow_html=True)
            with btn_col:
                if st.button("🗑️ Limpar lista", key="ct_limpar", help="Apaga toda a contagem atual"):
                    limpar_contagem()
                    st.rerun()

            # Origem dos pendentes: entradas (chegaram) × saídas sem venda
            _mot_pend = df_ct.loc[df_ct["status"] == "pendente", "motivo"].astype(str)
            _n_ent_ct = int(_mot_pend.str.startswith(_MOTIVO_ENTRADA).sum())
            _n_tr_ct = int(_mot_pend.str.startswith(_MOTIVO_TRANSF).sum())
            if _n_ent_ct or _n_tr_ct:
                _partes_ct = []
                if _n_ent_ct:
                    _partes_ct.append(f"📥 {_n_ent_ct} entrada(s) recente(s) (produto novo/recebido)")
                if _n_tr_ct:
                    _partes_ct.append(f"🔄 {_n_tr_ct} saída(s) sem venda (possível transferência)")
                st.caption("Nesta lista: " + " · ".join(_partes_ct))

            # Banner de conclusão quando tudo foi revisado
            if n_pend == 0 and n_total > 0:
                st.success(f"✅ Contagem concluída! {n_certas} certa(s) · {n_divs} divergência(s). Clique em 'Limpar lista' para encerrar.")

            if "contagem_div_open" not in st.session_state:
                st.session_state.contagem_div_open = set()

            cats = sorted(df_ct["categoria"].unique())
            for cat in cats:
                df_cat = df_ct[df_ct["categoria"] == cat]
                # Exibe apenas itens pendentes (confirmados somem da lista, igual ao repor loja)
                df_cat_pend = df_cat[df_cat["status"] == "pendente"]
                if df_cat_pend.empty:
                    continue
                n_cat_pend = len(df_cat_pend)
                n_cat_total = len(df_cat)
                st.markdown(
                    f'<div class="ct-cat-header">{cat} '
                    f'({n_cat_pend} pendente{"s" if n_cat_pend != 1 else ""}'
                    f'{f" de {n_cat_total}" if n_cat_total != n_cat_pend else ""})</div>',
                    unsafe_allow_html=True,
                )

                for _, item in df_cat_pend.iterrows():
                    item_id = int(item["id"])
                    prod = str(item["produto"])
                    qty = int(item["qtd_estoque"])
                    _cod = str(item["codigo"])
                    _qtd_sis = qty
                    _obs_existente = str(item.get("observacoes", "") or "")
                    # Itens pendentes normalmente têm motivo vazio; quando vêm do
                    # alerta de saída sem venda, motivo explica por que estão aqui.
                    _motivo_pend = str(item.get("motivo", "") or "")

                    col_info, col_b1, col_b2 = st.columns([5, 1.2, 1.2])

                    with col_info:
                        info_html = (
                            f'<span class="ct-nome">{prod}</span>'
                            f'<span class="ct-cod" style="color:var(--c-text-2);font-size:0.78em;margin-left:8px;font-weight:400;">#{_cod}</span>'
                            f'<span class="ct-qty">{qty} un</span>'
                            + (f'<div class="ct-motivo" style="color:var(--c-purple);">{_hx(_motivo_pend)}</div>' if _motivo_pend else '')
                            + (f'<div class="ct-motivo">{_hx(_obs_existente)}</div>' if _obs_existente else '')
                        )
                        st.markdown(f'<div class="ct-card pendente">{info_html}</div>', unsafe_allow_html=True)

                    with col_b1:
                        if st.button("✅ Certa", key=f"ct_ok_{item_id}", use_container_width=True):
                            atualizar_item_contagem(item_id, "certa", codigo=_cod, qtd_sistema=_qtd_sis)
                            st.session_state.contagem_div_open.discard(item_id)
                            st.rerun()

                    with col_b2:
                        if item_id not in st.session_state.contagem_div_open:
                            if st.button("❌ Divergência", key=f"ct_divbtn_{item_id}", use_container_width=True):
                                st.session_state.contagem_div_open.add(item_id)
                                st.rerun()
                        else:
                            if st.button("Cancelar", key=f"ct_cancel_open_{item_id}", use_container_width=True):
                                st.session_state.contagem_div_open.discard(item_id)
                                st.rerun()

                    if item_id in st.session_state.contagem_div_open:
                        # Verificar se já existem divergências ativas para este produto
                        _conn_check = get_db()
                        _divs_existentes = _conn_check.execute(
                            "SELECT cooperado, delta, status FROM divergencias WHERE UPPER(TRIM(codigo)) = UPPER(TRIM(?))",
                            [_cod]
                        ).fetchall()

                        _confirmar_apenas = False
                        if _divs_existentes:
                            # Montar texto descritivo das divergências existentes
                            _linhas_div = []
                            for _coop, _delta, _st_div in _divs_existentes:
                                _qtd_abs = abs(_delta)
                                _tipo_str = "falta" if _st_div == "falta" else "sobra"
                                _coop_str = _coop.strip() if _coop and _coop.strip() else "sem cooperado"
                                _linhas_div.append(f"👤 **{_coop_str}** — {_qtd_abs} un ({_tipo_str})")
                            _div_texto = "\n".join(_linhas_div)
                            st.warning(f"⚠️ **Divergência já registrada para este produto:**\n{_div_texto}")

                            _modo_key = f"ct_modo_{item_id}"
                            _modo_val = st.radio(
                                "Esta contagem:",
                                options=["Confirmar divergência existente (não cria novo registro)", "Registrar divergência adicional (soma ao total)"],
                                key=_modo_key,
                                index=0,
                            )
                            _confirmar_apenas = _modo_val.startswith("Confirmar")

                        fc1, fc2, fc3 = st.columns([3, 1.5, 1])
                        with fc1:
                            motivo_key = f"ct_motivo_{item_id}"
                            # Pré-preenche com a observação existente do produto (cooperado etc.)
                            if motivo_key not in st.session_state and _obs_existente:
                                st.session_state[motivo_key] = _obs_existente
                            motivo_val = st.text_input(
                                "Motivo da divergência",
                                key=motivo_key,
                                placeholder="Ex: produto vencido, faltando, danificado..."
                            )
                        with fc2:
                            qty_val = st.number_input(
                                "Qtd divergindo (− falta / + sobra)",
                                min_value=-9999, max_value=9999, value=0, step=1,
                                key=f"ct_qtd_{item_id}"
                            )
                        with fc3:
                            st.markdown("<div style='margin-top:26px'>", unsafe_allow_html=True)
                            if st.button("Confirmar", key=f"ct_conf_{item_id}", type="primary", use_container_width=True):
                                tipo_div_str = "sobra" if qty_val >= 0 else "falta"
                                ok = atualizar_item_contagem(
                                    item_id, "divergencia",
                                    motivo_val.strip(), abs(int(qty_val)),
                                    codigo=_cod, qtd_sistema=_qtd_sis,
                                    tipo_div=tipo_div_str,
                                    confirmar_apenas=_confirmar_apenas,
                                )
                                if not ok:
                                    st.warning(f"⚠️ Divergência salva na contagem, mas não refletiu no estoque (código: {_cod}). Reporte ao suporte.")
                                st.session_state.contagem_div_open.discard(item_id)
                                st.rerun()
                            st.markdown("</div>", unsafe_allow_html=True)

    if _dash_tab == _TAB_CONTAGEM:
        _aba_contagem()

    if _dash_tab == _TAB_VALIDADE:
        # ── CSS da aba ──────────────────────────────────────────────────────────
        st.markdown("""
        <style>
        .val-kpi-row{display:flex;gap:8px;margin-bottom:10px;flex-wrap:wrap;}
        .val-kpi{flex:1;min-width:80px;background:linear-gradient(135deg,var(--c-surface),var(--c-surface-2));
                 border:1px solid var(--c-line);border-radius:10px;padding:8px 10px;text-align:center;}
        .val-kpi-v{font-family:'IBM Plex Mono',monospace;font-size:1.1rem;font-weight:700;color:var(--c-ok);}
        .val-kpi-v.red{color:var(--c-crit);} .val-kpi-v.amber{color:var(--c-warn-ink);} .val-kpi-v.yellow{color:var(--c-warn-ink);}
        .val-kpi-l{font-size:0.58rem;color:var(--c-muted);text-transform:uppercase;letter-spacing:1px;}
        .val-badge{display:inline-block;padding:2px 10px;border-radius:20px;font-size:0.68rem;font-weight:700;}
        .val-vencido{background:rgba(255,90,90,.15);color:var(--c-crit);border:1px solid #FF5A5A55;}
        .val-30{background:rgba(255,90,90,.12);color:var(--c-crit);border:1px solid #FF5A5A55;}
        .val-60{background:rgba(255,176,32,.12);color:var(--c-warn-ink);border:1px solid #FFB02055;}
        .val-90{background:rgba(255,176,32,.10);color:var(--c-warn-ink);border:1px solid #FFB02055;}
        .val-ok{background:rgba(76,195,138,.10);color:var(--c-ok);border:1px solid #4CC38A55;}
        .val-section{font-size:0.72rem;font-weight:700;text-transform:uppercase;letter-spacing:1.5px;
                     color:var(--c-muted);margin:14px 0 4px;padding:0 2px;}
        .val-row{background:rgba(255,255,255,.02);border:1px solid rgba(255,255,255,.06);
                 border-radius:8px;padding:8px 10px;margin-bottom:4px;}
        .val-prod{font-weight:600;font-size:0.85rem;color:var(--c-text);}
        .val-meta{font-size:0.68rem;color:var(--c-muted);margin-top:2px;}
        .val-lote{font-family:'IBM Plex Mono',monospace;font-size:0.72rem;color:var(--c-muted);}
        .val-flag{font-size:0.7rem;margin-top:4px;line-height:1.35;}
        .val-flag.susp{color:var(--c-warn-ink);}
        .val-flag.div{color:var(--c-crit);}
        .val-flag.mural{color:var(--c-text-2);}
        </style>
        """, unsafe_allow_html=True)

        # ── Upload — substitui os dados no banco ─────────────────────────────
        with st.expander("📤 Enviar nova planilha de validade", expanded=False):
            uploaded_val = st.file_uploader(
                "Planilha SIG de validade (.xlsx)",
                type=["xlsx"],
                key="val_upload",
                help="Planilha SIG — relatório de produtos com lote, fabricação e vencimento",
                label_visibility="collapsed",
            )
            if uploaded_val is not None:
                try:
                    df_raw = pd.read_excel(uploaded_val, header=3, engine="openpyxl")
                    df_raw.columns = ["FILIAL", "GRUPO", "PRODUTO", "LOTE", "FABRICACAO", "VENCIMENTO", "QUANTIDADE", "VALOR"]
                    df_raw["FILIAL"]   = df_raw["FILIAL"].ffill()
                    df_raw["GRUPO"]    = df_raw["GRUPO"].ffill()
                    df_raw["PRODUTO"]  = df_raw["PRODUTO"].ffill()
                    df_parsed = df_raw[
                        df_raw["LOTE"].notna() &
                        (df_raw["LOTE"].astype(str).str.strip() != "Sum") &
                        (df_raw["LOTE"].astype(str).str.strip() != "")
                    ].copy()
                    df_parsed["VENCIMENTO"] = pd.to_datetime(df_parsed["VENCIMENTO"], errors="coerce")
                    df_parsed["FABRICACAO"] = pd.to_datetime(df_parsed["FABRICACAO"], errors="coerce")
                    df_parsed["QUANTIDADE"] = pd.to_numeric(df_parsed["QUANTIDADE"], errors="coerce").fillna(0).astype(int)
                    df_parsed["VALOR"]      = pd.to_numeric(df_parsed["VALOR"],      errors="coerce").fillna(0)

                    st.caption(f"✅ {len(df_parsed)} lotes encontrados na planilha.")

                    # ── Aviso de lotes AUTO ───────────────────────────────────
                    lotes_auto = df_parsed[
                        df_parsed["LOTE"].astype(str).str.upper().str.startswith("AUTO")
                    ]
                    if not lotes_auto.empty:
                        produtos_auto = lotes_auto["PRODUTO"].dropna().unique().tolist()
                        lista_produtos = "\n".join(f"• {p}" for p in produtos_auto[:15])
                        sufixo = f"\n• ...e mais {len(produtos_auto) - 15} produto(s)" if len(produtos_auto) > 15 else ""
                        st.warning(
                            f"⚠️ **{len(lotes_auto)} lote(s) com prefixo AUTO detectado(s)!**\n\n"
                            f"Lotes AUTO geralmente são gerados automaticamente pelo sistema com **data de validade incorreta**. "
                            f"Solicite ao responsável a **correção da data de validade** antes de salvar.\n\n"
                            f"**Produtos com lote AUTO:**\n{lista_produtos}{sufixo}"
                        )

                    if st.button("💾 Salvar no banco", type="primary", key="val_salvar"):
                        if save_validade_lotes(df_parsed):
                            st.success(f"✅ {len(df_parsed)} lotes salvos no banco com sucesso!")
                            if not lotes_auto.empty:
                                st.warning(f"⚠️ Lembre-se: {len(lotes_auto)} lote(s) AUTO foram salvos com possível validade incorreta. Solicite a correção!")
                            st.rerun()
                except Exception as e:
                    st.error(f"❌ Erro ao processar planilha: {_msg_erro_banco(e)}")
                    st.info("Verifique se é a planilha SIG de validade com as colunas: FILIAL, GRUPO, PRODUTO, LOTE, FABRICAÇÃO, VENCIMENTO, QUANTIDADE, VALOR")

        lotes_historico.render_historico_lotes(get_db, sync_db)

        # ── Carrega dados do banco ────────────────────────────────────────────
        df_val_db = get_validade_lotes()

        if df_val_db.empty:
            st.markdown("""
            <div style="text-align:center;padding:40px 20px;color:var(--c-muted);">
                <div style="font-size:2.5rem;margin-bottom:12px;">📋</div>
                <div style="font-size:0.9rem;margin-bottom:6px;">Nenhuma planilha carregada ainda</div>
                <div style="font-size:0.75rem;">Use o botão acima para enviar a planilha SIG de validade</div>
            </div>
            """, unsafe_allow_html=True)
        else:
            upload_date = get_validade_upload_date()
            try:
                upload_date_fmt = datetime.strptime(upload_date, "%Y-%m-%d %H:%M:%S").strftime("%d/%m/%Y %H:%M")
            except Exception:
                upload_date_fmt = upload_date
            st.caption(f"☁️ Dados carregados do banco · Última atualização: **{upload_date_fmt}** · {len(df_val_db)} lotes")

            hoje = pd.Timestamp.now().normalize()
            df_val_db["DIAS"]   = (df_val_db["VENCIMENTO"] - hoje).dt.days
            df_val_db["STATUS"] = df_val_db["DIAS"].apply(
                lambda d: "VENCIDO" if d < 0
                else "≤30 dias"  if d <= 30
                else "≤60 dias"  if d <= 60
                else "≤90 dias"  if d <= 90
                else "OK"
            )

            # ── KPIs ──────────────────────────────────────────────────────────
            n_vencidos = int((df_val_db["STATUS"] == "VENCIDO").sum())
            n_30       = int((df_val_db["STATUS"] == "≤30 dias").sum())
            n_60       = int((df_val_db["STATUS"] == "≤60 dias").sum())
            n_90       = int((df_val_db["STATUS"] == "≤90 dias").sum())
            n_ok       = int((df_val_db["STATUS"] == "OK").sum())
            val_risco  = df_val_db[df_val_db["STATUS"].isin(["VENCIDO","≤30 dias","≤60 dias"])]["VALOR"].sum()

            st.markdown(f"""
            <div class="val-kpi-row">
                <div class="val-kpi"><div class="val-kpi-v red">{n_vencidos}</div><div class="val-kpi-l">Vencidos</div></div>
                <div class="val-kpi"><div class="val-kpi-v red">{n_30}</div><div class="val-kpi-l">≤30 dias</div></div>
                <div class="val-kpi"><div class="val-kpi-v amber">{n_60}</div><div class="val-kpi-l">≤60 dias</div></div>
                <div class="val-kpi"><div class="val-kpi-v yellow">{n_90}</div><div class="val-kpi-l">≤90 dias</div></div>
                <div class="val-kpi"><div class="val-kpi-v">{n_ok}</div><div class="val-kpi-l">OK</div></div>
                <div class="val-kpi"><div class="val-kpi-v red">R$ {val_risco:,.0f}</div><div class="val-kpi-l">Valor em risco</div></div>
            </div>
            """, unsafe_allow_html=True)

            # ── Filtros ────────────────────────────────────────────────────────
            fc1, fc2, fc3 = st.columns([2, 2, 1])
            with fc1:
                grupos = ["Todos"] + sorted(df_val_db["GRUPO"].dropna().unique().tolist())
                grupo_sel = st.selectbox("Grupo", grupos, key="val_grupo")
            with fc2:
                status_opts = ["Todos", "≤30 dias", "≤60 dias", "≤90 dias", "OK"]
                status_sel = st.selectbox("Status", status_opts, key="val_status", index=0)
            with fc3:
                mostrar_ok = st.checkbox("Mostrar OK", value=False, key="val_show_ok")

            df_show = df_val_db[df_val_db["STATUS"] != "VENCIDO"].copy()
            if grupo_sel != "Todos":
                df_show = df_show[df_show["GRUPO"] == grupo_sel]
            if status_sel != "Todos":
                df_show = df_show[df_show["STATUS"] == status_sel]
            elif not mostrar_ok:
                df_show = df_show[df_show["STATUS"] != "OK"]
            df_show = df_show.sort_values("DIAS")

            # ── Marcas por lote: ⚠️ suspeito, divergência aberta, recado do Mural ──
            _alertas_val = get_alertas_validade()
            _marcas = [
                (motivos_lote_suspeito(r["LOTE"], r["FABRICACAO"], r["VENCIMENTO"]),
                 *alertas_do_lote(_alertas_val, r["PRODUTO"]))
                for _, r in df_show.iterrows()
            ]
            df_show["CONFERIR"] = ["; ".join(m[0]) for m in _marcas]
            df_show["DIVERGENCIA"] = ["; ".join(m[1]) for m in _marcas]
            df_show["MURAL"] = ["; ".join(f"#{i}: {t}" for i, t in m[2]) for m in _marcas]
            _n_susp = sum(1 for m in _marcas if m[0])
            _n_div = sum(1 for m in _marcas if m[1])
            _n_mur = sum(1 for m in _marcas if m[2])
            if _n_susp or _n_div or _n_mur:
                st.caption(
                    f"⚠️ {_n_susp} lote(s) para conferir no carimbo · "
                    f"🔴 {_n_div} com divergência aberta · 📌 {_n_mur} com recado no Mural"
                )

            # ── Lista de lotes ─────────────────────────────────────────────────
            badge_map = {
                "VENCIDO":   '<span class="val-badge val-vencido">🔴 VENCIDO</span>',
                "≤30 dias":  '<span class="val-badge val-30">🟠 ≤30 dias</span>',
                "≤60 dias":  '<span class="val-badge val-60">🟡 ≤60 dias</span>',
                "≤90 dias":  '<span class="val-badge val-90">⚪ ≤90 dias</span>',
                "OK":        '<span class="val-badge val-ok">🟢 OK</span>',
            }

            st.markdown(f'<div class="val-section">{len(df_show)} lote(s) encontrado(s)</div>', unsafe_allow_html=True)

            for _, row in df_show.iterrows():
                prod_nome = str(row["PRODUTO"]).split(" - ", 1)[-1] if " - " in str(row["PRODUTO"]) else str(row["PRODUTO"])
                lote      = str(row["LOTE"])
                grp_nome  = str(row["GRUPO"])
                venc_str  = row["VENCIMENTO"].strftime("%d/%m/%Y") if pd.notna(row["VENCIMENTO"]) else "?"
                dias_str  = f"{abs(int(row['DIAS']))} dias {'atrás' if row['DIAS'] < 0 else 'restantes'}" if pd.notna(row["DIAS"]) else ""
                qtd       = int(row["QUANTIDADE"])
                valor     = float(row["VALOR"])
                badge_html = badge_map.get(row["STATUS"], row["STATUS"])
                _flags = ""
                if row["CONFERIR"]:
                    _flags += f'<div class="val-flag susp">⚠️ Conferir no carimbo: {_hx(row["CONFERIR"])}</div>'
                if row["DIVERGENCIA"]:
                    _flags += f'<div class="val-flag div">🔴 Divergência aberta: {_hx(row["DIVERGENCIA"])}</div>'
                if row["MURAL"]:
                    _flags += f'<div class="val-flag mural">📌 Mural: {_hx(row["MURAL"])}</div>'
                _susp_ico = "⚠️ " if row["CONFERIR"] else ""

                st.markdown(f"""
                <div class="val-row">
                    <div style="display:flex;justify-content:space-between;align-items:flex-start;flex-wrap:wrap;gap:4px;">
                        <span class="val-prod">{_susp_ico}{_hx(prod_nome)}</span>
                        {badge_html}
                    </div>
                    <div class="val-meta">
                        <span class="val-lote">Lote: {_hx(lote)}</span>
                        &nbsp;·&nbsp; Grupo: {grp_nome}
                        &nbsp;·&nbsp; Vencimento: {venc_str}
                        &nbsp;·&nbsp; {dias_str}
                        &nbsp;·&nbsp; Qtd: {qtd} un
                        &nbsp;·&nbsp; Valor: R$ {valor:,.2f}
                    </div>{_flags}
                </div>
                """, unsafe_allow_html=True)

            # ── Download CSV ───────────────────────────────────────────────────
            st.markdown("---")
            csv_val = df_show[["GRUPO","PRODUTO","LOTE","FABRICACAO","VENCIMENTO","QUANTIDADE","VALOR","STATUS","DIAS",
                               "CONFERIR","DIVERGENCIA","MURAL"]].copy()
            csv_val["FABRICACAO"] = csv_val["FABRICACAO"].dt.strftime("%d/%m/%Y")
            csv_val["VENCIMENTO"] = csv_val["VENCIMENTO"].dt.strftime("%d/%m/%Y")
            csv_bytes = csv_val.to_csv(index=False).encode("utf-8-sig")
            st.download_button(
                "⬇️ Exportar lista filtrada (.csv)",
                data=csv_bytes,
                file_name=f"validade_{datetime.now(tz=_BRT).strftime('%Y%m%d')}.csv",
                mime="text/csv",
                key="val_download"
            )

    # ══════════════════════════════════════════════════════════════════════════
    # TAB 11 — HISTÓRICO DE VENDAS
    # ══════════════════════════════════════════════════════════════════════════
    if _dash_tab == _TAB_HISTORICO:
        if n_pendentes > 0:
            st.warning(f"⚠️ {n_pendentes} produto(s) sem princípio ativo cadastrado")
            with st.expander("📋 Ver produtos pendentes de classificação", expanded=True):
                for produto, categoria, criado_em in pendentes_pa:
                    col1, col2, col3 = st.columns([4, 2, 1])
                    with col1:
                        st.write(f"**{produto}**")
                    with col2:
                        tag_color = {
                            "HERBICIDAS": "🟢",
                            "FUNGICIDAS": "🟡",
                            "INSETICIDAS": "🟣",
                            "NEMATICIDAS": "🔵"
                        }.get(categoria, "⚪")
                        st.write(f"{tag_color} `{categoria}`")
                    with col3:
                        st.write(criado_em[:10] if criado_em else "")

                st.info("💡 Acesse a aba **Princípio Ativo** para cadastrar.")

        df_dia   = get_vendas_por_dia()
        df_top   = get_top_produtos_historico(top_n=20)
        periodo  = get_periodo_vendas()

        if df_dia.empty:
            st.markdown("""
            <div style="text-align:center;padding:40px 20px;color:var(--c-muted);">
                <div style="font-size:2.5rem;">📊</div>
                <div>Nenhum histórico ainda. Comece a enviar as planilhas diárias de vendas.</div>
            </div>
            """, unsafe_allow_html=True)
        else:
            # ── KPIs do período ──────────────────────────────────────────
            total_unidades = int(df_dia["total_vendido"].sum())
            media_dia      = round(df_dia["total_vendido"].mean(), 1)
            melhor_dia_row = df_dia.loc[df_dia["total_vendido"].idxmax()]
            melhor_dia     = str(melhor_dia_row["dia"])
            melhor_qtd     = int(melhor_dia_row["total_vendido"])

            k1, k2, k3, k4 = st.columns(4)
            k1.metric("📅 Dias com dados", periodo)
            k2.metric("📦 Total vendido", f"{total_unidades:,}".replace(",", "."))
            k3.metric("📈 Média/dia", f"{media_dia:.0f} un.")
            k4.metric("🏆 Melhor dia", f"{melhor_qtd} un.", melhor_dia)

            # ── Gráfico de linha: unidades vendidas por dia ───────────────
            st.markdown("##### Unidades vendidas por dia")
            dias_label = [str(d) for d in df_dia["dia"]]

            fig_linha = go.Figure()
            fig_linha.add_trace(go.Scatter(
                x=dias_label,
                y=df_dia["total_vendido"],
                mode="lines+markers",
                line=dict(color="#4CC38A", width=2),
                marker=dict(size=5, color="#4CC38A"),
                fill="tozeroy",
                fillcolor="rgba(76,195,138,0.08)",
                hovertemplate="<b>%{x}</b><br>%{y} unidades<extra></extra>",
            ))
            fig_linha.update_layout(
                **_PLOTLY_LAYOUT,
                height=280,
                xaxis=dict(
                    gridcolor="#2E3036",
                    tickangle=-45,
                    tickfont=dict(size=9),
                ),
                yaxis=dict(gridcolor="#2E3036", title="Unidades"),
                showlegend=False,
            )
            st.plotly_chart(fig_linha, use_container_width=True,
                            config={"displayModeBar": False, "editable": False, "scrollZoom": False})

            # ── Gráfico de barras: top produtos ───────────────────────────
            if not df_top.empty:
                st.markdown("##### Top 20 produtos mais vendidos no período")

                # nome curto para caber no gráfico
                df_top["nome_curto"] = df_top["produto"].apply(
                    lambda p: (p.split(" - ")[-1] if " - " in p else p)[:35]
                )
                cores_top = [_get_color(g) for g in df_top["grupo"]]

                fig_top_h = go.Figure()
                fig_top_h.add_trace(go.Bar(
                    y=df_top["nome_curto"][::-1],
                    x=df_top["total"][::-1],
                    orientation="h",
                    marker=dict(color=cores_top[::-1], cornerradius=4),
                    text=df_top["total"][::-1].apply(lambda v: f"{int(v):,}".replace(",", ".")),
                    textposition="outside",
                    textfont=dict(size=9, color="#C8C9CC"),
                    hovertemplate="<b>%{y}</b><br>%{x} unidades<extra></extra>",
                ))
                fig_top_h.update_layout(
                    **_PLOTLY_LAYOUT,
                    height=max(400, len(df_top) * 28),
                    xaxis=dict(gridcolor="#2E3036", title="Unidades vendidas"),
                    yaxis=dict(gridcolor="rgba(0,0,0,0)", tickfont=dict(size=9),
                               categoryorder="total ascending"),
                    showlegend=False,
                )
                st.plotly_chart(fig_top_h, use_container_width=True,
                                config={"displayModeBar": False, "editable": False, "scrollZoom": False})

            st.markdown("---")
            build_infograficos_tab()

            # ── Botão para zerar histórico ────────────────────────────────
            if st.button("🗑️ Zerar histórico de vendas", key="hist_zerar", type="secondary"):
                st.session_state["hist_confirmar_zerar"] = True

            if st.session_state.get("hist_confirmar_zerar"):
                st.warning("Tem certeza? Isso apaga todo o histórico acumulado de vendas.")
                senha_zerar = st.text_input(
                    "Senha de edição",
                    type="password",
                    key="hist_zerar_senha",
                    placeholder="Digite a senha para confirmar…",
                )
                col_sim, col_nao = st.columns(2)
                with col_sim:
                    if st.button("✅ Sim, zerar", key="hist_zerar_sim", type="primary", use_container_width=True):
                        if not _senha_confere(senha_zerar, EDIT_PASSWORD):
                            st.error("Senha incorreta. Operação não realizada.")
                        else:
                            get_db().execute("DELETE FROM vendas_historico")
                            get_db().execute("COMMIT")
                            sync_db()
                            st.session_state.pop("hist_confirmar_zerar", None)
                            st.session_state.pop("alertas_cache", None)
                            st.success("Histórico zerado. Comece a enviar as planilhas do novo período.")
                            st.rerun()
                with col_nao:
                    if st.button("✖ Cancelar", key="hist_zerar_nao", use_container_width=True):
                        st.session_state.pop("hist_confirmar_zerar", None)
                        st.rerun()

        # ── Variações de Quantidade Detectadas ───────────────────────────────
        _var_count = get_variacoes_pendentes_count()
        _badge_color = "#FFB020" if _var_count > 0 else "#A3A5AB"
        _badge_txt = f"{_var_count} pendentes"
        st.markdown(
            f'<div style="display:flex;align-items:center;gap:10px;margin:24px 0 12px 0;">'
            f'<span style="font-size:1.05rem;font-weight:700;color:var(--c-text);">⚠️ Variações de Quantidade Detectadas</span>'
            f'<span style="background:{_badge_color};color:#111111;font-family:\'IBM Plex Mono\',monospace;'
            f'font-size:0.72rem;font-weight:700;padding:2px 10px;border-radius:20px;">{_badge_txt}</span>'
            f'</div>',
            unsafe_allow_html=True,
        )

        _col_var1, _col_var2, _col_var3 = st.columns([1, 2, 1])
        with _col_var1:
            _apenas_pend = st.checkbox("Mostrar apenas pendentes", value=True, key="var_apenas_pend")
        with _col_var2:
            _dir_filter = st.radio(
                "Direção",
                ["Todos", "Aumentou ▲", "Diminuiu ▼"],
                horizontal=True,
                key="var_dir_filter",
                label_visibility="collapsed",
            )
        with _col_var3:
            if _var_count > 0:
                if st.button("🗑️ Limpar todos pendentes", key="var_limpar_todos", use_container_width=True):
                    _n_limpos = limpar_variacoes_pendentes()
                    st.session_state.pop("alertas_cache", None)
                    st.toast(f"✅ {_n_limpos} variação(ões) marcadas como verificadas.")
                    st.rerun()

        _df_var = get_variacoes(apenas_pendentes=_apenas_pend)

        if not _df_var.empty:
            if _dir_filter == "Aumentou ▲":
                _df_var = _df_var[_df_var["delta"] > 0]
            elif _dir_filter == "Diminuiu ▼":
                _df_var = _df_var[_df_var["delta"] < 0]

        if _df_var.empty:
            st.markdown(
                '<div style="text-align:center;padding:20px;color:var(--c-muted);">'
                '✅ Nenhuma variação pendente</div>',
                unsafe_allow_html=True,
            )
        else:
            for _, _vr in _df_var.iterrows():
                _delta_color = "#4CC38A" if _vr["delta"] > 0 else "#FF5A5A"
                _delta_sign = "+" if _vr["delta"] > 0 else ""
                _delta_arrow = "▲" if _vr["delta"] > 0 else "▼"
                _card_html = (
                    f'<div style="background:linear-gradient(135deg,var(--c-surface),var(--c-surface-2));'
                    f'border:1px solid rgba(255,255,255,0.07);border-radius:10px;'
                    f'padding:12px 16px;margin-bottom:8px;display:flex;'
                    f'align-items:center;justify-content:space-between;gap:12px;">'
                    f'<div style="flex:1;min-width:0;">'
                    f'<div style="font-family:\'IBM Plex Sans\',sans-serif;font-weight:600;'
                    f'color:var(--c-text);font-size:0.9rem;white-space:nowrap;overflow:hidden;'
                    f'text-overflow:ellipsis;" title="{_vr["produto"]}">{_vr["produto"]}</div>'
                    f'<div style="font-family:\'IBM Plex Mono\',monospace;font-size:0.82rem;'
                    f'color:var(--c-text-2);margin-top:2px;">'
                    f'{int(_vr["qtd_anterior"])} → {int(_vr["qtd_atual"])} '
                    f'<span style="color:{_delta_color};font-weight:700;">'
                    f'{_delta_arrow} {_delta_sign}{int(_vr["delta"])}</span>'
                    f'</div>'
                    f'</div>'
                    f'<div style="font-family:\'IBM Plex Mono\',monospace;font-size:0.72rem;'
                    f'color:var(--c-muted);white-space:nowrap;">{str(_vr["detectado_em"])[:16]}</div>'
                    f'</div>'
                )
                _btn_col, _card_col = st.columns([1, 5])
                with _card_col:
                    st.markdown(_card_html, unsafe_allow_html=True)
                with _btn_col:
                    if _vr["status"] == "pendente":
                        if st.button("✓ Verificado", key=f"var_check_{_vr['id']}", use_container_width=True):
                            marcar_variacao_verificada(int(_vr["id"]))
                            st.rerun()


    # ══════════════════════════════════════════════════════════════════════════
    # TAB 12 — ESTOQUE POR PRINCÍPIO ATIVO
    # ══════════════════════════════════════════════════════════════════════════
    if _dash_tab == _TAB_PATIVOS:
        build_principios_ativos_tab(df_mestre, df_pa)

    # ══════════════════════════════════════════════════════════════════════════
    # TAB MATERIAIS — Materiais Em Poder de Terceiros (MATR480)
    # ══════════════════════════════════════════════════════════════════════════
    if _dash_tab == _TAB_ESTOCADOS:
        st.markdown(
            '<div style="font-size:1.05rem;font-weight:700;color:var(--c-text);'
            'margin-bottom:12px;">🏪 Produtos armazenados dos Cooperados</div>',
            unsafe_allow_html=True,
        )

        # Grupos de equipamentos sempre ocultos
        _GRUPOS_OCULTOS_PADRAO = (
            "MAQUINARIOS E FERRAMENTAS",
            "EQUIPAMENTOS DE INFORMATICA",
            "MAQUINAS E IMPLEMENTOS AGRICOLAS",
        )

        # ── Retiradas dos cooperados ───────────────────────────────────────
        # Cada importação de PDF compara os saldos com os do relatório anterior;
        # o que diminuiu fica registrado aqui como retirada do cooperado.
        _ver_retiradas = st.toggle(
            "📤 Retiradas dos cooperados",
            key="matr480_ver_retiradas",
            help=(
                "Mostra o cooperado, o produto e a quantidade que saiu, comparando "
                "o PDF importado com o relatório anterior. Escolha o dia no calendário."
            ),
        )

        if _ver_retiradas:
            _datas_ret = get_retiradas_datas()

            def _fmt_qtd(_v: float) -> str:
                _txt = f"{_v:,.2f}" if abs(_v - round(_v)) > 0.001 else f"{_v:,.0f}"
                return _txt.replace(",", "X").replace(".", ",").replace("X", ".")

            if not _datas_ret:
                st.info(
                    "Nenhuma retirada registrada ainda. As retiradas são detectadas "
                    "automaticamente na **segunda** importação de PDF em diante: o "
                    "sistema compara o saldo de cada cooperado com o do relatório "
                    "anterior e registra o que diminuiu."
                )
            else:
                try:
                    _data_padrao = datetime.strptime(_datas_ret[0], "%Y-%m-%d").date()
                except (ValueError, TypeError):
                    _data_padrao = datetime.now(tz=_BRT).date()

                # Modo de visualização: dia específico ou mês inteiro
                _ret_modo = st.radio(
                    "Período",
                    ["📅 Por dia", "📆 Mês inteiro"],
                    horizontal=True,
                    key="matr480_ret_modo",
                    label_visibility="collapsed",
                )
                _ret_modo_mes = _ret_modo == "📆 Mês inteiro"

                if _ret_modo_mes:
                    # Extrai meses únicos das datas disponíveis
                    _meses_disp = sorted(
                        {_d[:7] for _d in _datas_ret if _d},
                        reverse=True,
                    )
                    _mes_opts = [
                        datetime.strptime(_m, "%Y-%m").strftime("%B/%Y").capitalize()
                        for _m in _meses_disp
                    ]
                    _rmc1, _rmc2 = st.columns([1, 2])
                    with _rmc1:
                        _mes_idx = st.selectbox(
                            "📆 Mês",
                            range(len(_mes_opts)),
                            format_func=lambda i: _mes_opts[i],
                            key="matr480_ret_mes",
                        )
                    _ano_mes_sel = _meses_disp[_mes_idx]

                    _df_ret_mes = get_retiradas_mes(
                        ano_mes=_ano_mes_sel,
                        grupos_excluir=_GRUPOS_OCULTOS_PADRAO,
                    )

                    with _rmc2:
                        _coop_mes_opts = ["Todos"] + sorted(
                            _df_ret_mes["cooperado"].dropna().unique().tolist()
                        )
                        if st.session_state.get("matr480_ret_coop_mes", "Todos") not in _coop_mes_opts:
                            st.session_state["matr480_ret_coop_mes"] = "Todos"
                        _coop_mes_sel = st.selectbox(
                            "Cooperado",
                            _coop_mes_opts,
                            key="matr480_ret_coop_mes",
                            help="Digite para filtrar por nome do cooperado",
                        )

                    _dias_mes = sorted(
                        {_d for _d in _datas_ret if _d and _d[:7] == _ano_mes_sel}
                    )
                    _dias_mes_txt = ", ".join(
                        datetime.strptime(_d, "%Y-%m-%d").strftime("%d/%m")
                        for _d in _dias_mes
                    )
                    st.caption(f"📆 Dias com retiradas neste mês: {_dias_mes_txt or '—'}")

                    if _coop_mes_sel != "Todos":
                        _df_ret_mes = _df_ret_mes[_df_ret_mes["cooperado"] == _coop_mes_sel]

                    if _df_ret_mes.empty:
                        st.info(f"Nenhuma retirada registrada em {_mes_opts[_mes_idx]}.")
                    else:
                        # Consolida por cooperado + produto somando todas as retiradas do mês
                        _ret_mes_agg = (
                            _df_ret_mes
                            .groupby(["cooperado", "descricao"], as_index=False)
                            .agg(
                                codigo_produto=("codigo_produto", "first"),
                                qtd_retirada=("qtd_retirada", "sum"),
                                ocorrencias=("data_movimento", "nunique"),
                            )
                            .sort_values(["cooperado", "descricao"])
                        )

                        _mr1, _mr2, _mr3 = st.columns(3)
                        _mr1.metric("Cooperados", _ret_mes_agg["cooperado"].nunique())
                        _mr2.metric("Produtos distintos", _ret_mes_agg["descricao"].nunique())
                        _mr3.metric(
                            "Total retirado (un.)",
                            _fmt_qtd(float(_ret_mes_agg["qtd_retirada"].sum())),
                        )

                        for _coop_r in _ret_mes_agg["cooperado"].unique().tolist():
                            _df_cr = _ret_mes_agg[_ret_mes_agg["cooperado"] == _coop_r]
                            _tot_cr = float(_df_cr["qtd_retirada"].sum())
                            st.markdown(
                                f'<div style="margin:16px 0 6px;padding:8px 14px;'
                                f'background:var(--c-line);border-left:4px solid var(--c-warn);border-radius:4px;">'
                                f'<span style="color:var(--c-text);font-weight:700;font-size:0.9rem;">👤 {_coop_r}</span>'
                                f'<span style="color:var(--c-muted);font-size:0.73rem;margin-left:10px;">'
                                f'{len(_df_cr)} produto(s) · Retirado no mês: '
                                f'<b style="color:var(--c-warn-ink)">{_fmt_qtd(_tot_cr)}</b> un.'
                                f'</span></div>',
                                unsafe_allow_html=True,
                            )
                            _rows_mes = ""
                            for _, _rr in _df_cr.iterrows():
                                _ocorr = int(_rr["ocorrencias"])
                                _dias_label = f"{_ocorr} dia{'s' if _ocorr != 1 else ''}"
                                _rows_mes += (
                                    f'<tr>'
                                    f'<td style="padding:7px 10px;color:var(--c-text);">{_rr["descricao"]}</td>'
                                    f'<td style="padding:7px 10px;color:var(--c-muted);font-size:0.78rem;">{_rr["codigo_produto"]}</td>'
                                    f'<td style="padding:7px 10px;color:var(--c-text-2);font-size:0.78rem;text-align:center;">{_dias_label}</td>'
                                    f'<td style="padding:7px 10px;color:var(--c-warn-ink);font-weight:700;text-align:right;">'
                                    f'−{_fmt_qtd(float(_rr["qtd_retirada"]))} un.</td>'
                                    f'</tr>'
                                )
                            st.markdown(
                                f'<table style="width:100%;border-collapse:collapse;'
                                f'background:var(--c-surface-2);border-radius:12px;overflow:hidden;margin-bottom:4px;">'
                                f'<thead><tr style="background:var(--c-line);">'
                                f'<th style="padding:8px 10px;text-align:left;color:var(--c-muted);font-size:0.75rem;font-weight:600;">PRODUTO</th>'
                                f'<th style="padding:8px 10px;text-align:left;color:var(--c-muted);font-size:0.75rem;font-weight:600;">CÓDIGO</th>'
                                f'<th style="padding:8px 10px;text-align:center;color:var(--c-muted);font-size:0.75rem;font-weight:600;">OCORRÊNCIAS</th>'
                                f'<th style="padding:8px 10px;text-align:right;color:var(--c-muted);font-size:0.75rem;font-weight:600;">TOTAL RETIRADO</th>'
                                f'</tr></thead>'
                                f'<tbody>{_rows_mes}</tbody>'
                                f'</table>',
                                unsafe_allow_html=True,
                            )

                        _csv_mes = _ret_mes_agg.rename(columns={
                            "cooperado": "COOPERADO",
                            "descricao": "PRODUTO",
                            "codigo_produto": "CODIGO",
                            "qtd_retirada": "QTD_RETIRADA_MES",
                            "ocorrencias": "DIAS_COM_RETIRADA",
                        }).to_csv(index=False, sep=";", decimal=",")
                        st.download_button(
                            f"⬇️ Baixar retiradas de {_mes_opts[_mes_idx]} (.csv)",
                            data=_csv_mes.encode("utf-8-sig"),
                            file_name=f"retiradas_{_ano_mes_sel}.csv",
                            mime="text/csv",
                            key="matr480_ret_mes_dl",
                            use_container_width=True,
                        )

                else:
                    _rc1, _rc2 = st.columns([1, 2])
                    with _rc1:
                        _dia_ret = st.date_input(
                            "📅 Dia da retirada",
                            value=_data_padrao,
                            format="DD/MM/YYYY",
                            key="matr480_ret_data",
                        )
                    _dia_ret_str = _dia_ret.strftime("%Y-%m-%d") if _dia_ret else ""

                    _df_ret_dia = get_retiradas_terceiros(
                        data_movimento=_dia_ret_str,
                        grupos_excluir=_GRUPOS_OCULTOS_PADRAO,
                    )

                    with _rc2:
                        _coop_ret_opts = ["Todos"] + sorted(
                            _df_ret_dia["cooperado"].dropna().unique().tolist()
                        )
                        if st.session_state.get("matr480_ret_coop", "Todos") not in _coop_ret_opts:
                            st.session_state["matr480_ret_coop"] = "Todos"
                        _coop_ret_sel = st.selectbox(
                            "Cooperado",
                            _coop_ret_opts,
                            key="matr480_ret_coop",
                            help="Digite para filtrar por nome do cooperado",
                        )

                    _dias_txt = ", ".join(
                        datetime.strptime(_d, "%Y-%m-%d").strftime("%d/%m/%Y")
                        for _d in _datas_ret[:10]
                        if _d
                    )
                    if len(_datas_ret) > 10:
                        _dias_txt += f" e mais {len(_datas_ret) - 10}"
                    st.caption(f"📆 Dias com retiradas registradas: {_dias_txt}")

                    if _coop_ret_sel != "Todos":
                        _df_ret_dia = _df_ret_dia[_df_ret_dia["cooperado"] == _coop_ret_sel]

                    if _df_ret_dia.empty:
                        st.info(
                            f"Nenhuma retirada registrada em "
                            f"{_dia_ret.strftime('%d/%m/%Y') if _dia_ret else '—'}."
                        )
                    else:
                        # Consolida por cooperado + produto (uma linha por produto)
                        _ret_agg = (
                            _df_ret_dia
                            .groupby(["cooperado", "descricao"], as_index=False)
                            .agg(
                                codigo_produto=("codigo_produto", "first"),
                                qtd_anterior=("qtd_anterior", "sum"),
                                qtd_atual=("qtd_atual", "sum"),
                                qtd_retirada=("qtd_retirada", "sum"),
                            )
                            .sort_values(["cooperado", "descricao"])
                        )

                        _ret_agg["_zerado"] = _ret_agg["qtd_atual"] <= 0
                        _ret_saldo = _ret_agg[~_ret_agg["_zerado"]]
                        _ret_zero = _ret_agg[_ret_agg["_zerado"]]

                        _mr1, _mr2, _mr3, _mr4 = st.columns(4)
                        _mr1.metric("Cooperados", _ret_agg["cooperado"].nunique())
                        _mr2.metric(
                            "Produtos",
                            len(_ret_agg),
                            help=f"{len(_ret_saldo)} ainda com saldo · {len(_ret_zero)} zerados",
                        )
                        _mr3.metric(
                            "Total retirado (un.)",
                            _fmt_qtd(float(_ret_agg["qtd_retirada"].sum())),
                        )
                        _mr4.metric(
                            "Ainda armazenado (un.)",
                            _fmt_qtd(float(_ret_saldo["qtd_atual"].sum())),
                        )

                        _th = (
                            'padding:8px 10px;color:var(--c-muted);'
                            'font-size:0.75rem;font-weight:600;'
                        )

                        def _render_ret_secao(_df_sec, _titulo, _cor, _com_saldo):
                            st.markdown(
                                f'<div style="margin:22px 0 4px;color:{_cor};font-weight:800;'
                                f'font-size:1rem;letter-spacing:.02em;">{_titulo} '
                                f'<span style="color:var(--c-muted);font-weight:500;font-size:0.8rem;">'
                                f'· {len(_df_sec)} produto(s) de '
                                f'{_df_sec["cooperado"].nunique()} cooperado(s)</span></div>',
                                unsafe_allow_html=True,
                            )
                            for _coop_r in _df_sec["cooperado"].unique().tolist():
                                _df_cr = _df_sec[_df_sec["cooperado"] == _coop_r]
                                _tot_cr = float(_df_cr["qtd_retirada"].sum())
                                _resta_txt = (
                                    f' · Resta: <b style="color:var(--c-info)">'
                                    f'{_fmt_qtd(float(_df_cr["qtd_atual"].sum()))}</b> un.'
                                    if _com_saldo else ""
                                )
                                st.markdown(
                                    f'<div style="margin:12px 0 6px;padding:8px 14px;'
                                    f'background:var(--c-line);border-left:4px solid {_cor};border-radius:4px;">'
                                    f'<span style="color:var(--c-text);font-weight:700;font-size:0.9rem;">👤 {_coop_r}</span>'
                                    f'<span style="color:var(--c-muted);font-size:0.73rem;margin-left:10px;">'
                                    f'{len(_df_cr)} produto(s) · Retirado: '
                                    f'<b style="color:var(--c-warn-ink)">{_fmt_qtd(_tot_cr)}</b> un.'
                                    f'{_resta_txt}</span></div>',
                                    unsafe_allow_html=True,
                                )
                                _rows_ret = ""
                                for _, _rr in _df_cr.iterrows():
                                    if _com_saldo:
                                        _ult_col = (
                                            f'<td style="padding:7px 10px;text-align:right;white-space:nowrap;">'
                                            f'<span style="display:inline-block;min-width:64px;padding:3px 10px;'
                                            f'border-radius:999px;background:var(--c-info-soft);'
                                            f'color:var(--c-info);font-weight:800;font-size:1.05rem;">'
                                            f'{_fmt_qtd(float(_rr["qtd_atual"]))}</span></td>'
                                        )
                                    else:
                                        _ult_col = (
                                            f'<td style="padding:7px 10px;text-align:right;color:var(--c-label);'
                                            f'font-size:0.8rem;font-weight:600;white-space:nowrap;">ZERADO</td>'
                                        )
                                    _rows_ret += (
                                        f'<tr>'
                                        f'<td style="padding:7px 10px;color:var(--c-text);">{_rr["descricao"]}</td>'
                                        f'<td style="padding:7px 10px;color:var(--c-muted);font-size:0.78rem;">{_rr["codigo_produto"]}</td>'
                                        f'<td style="padding:7px 10px;color:var(--c-text-2);font-size:0.85rem;text-align:right;">'
                                        f'{_fmt_qtd(float(_rr["qtd_anterior"]))}</td>'
                                        f'<td style="padding:7px 10px;color:var(--c-warn-ink);font-weight:700;text-align:right;white-space:nowrap;">'
                                        f'−{_fmt_qtd(float(_rr["qtd_retirada"]))}</td>'
                                        f'{_ult_col}'
                                        f'</tr>'
                                    )
                                st.markdown(
                                    f'<table style="width:100%;border-collapse:collapse;'
                                    f'background:var(--c-surface-2);border-radius:12px;overflow:hidden;margin-bottom:4px;">'
                                    f'<thead><tr style="background:var(--c-line);">'
                                    f'<th style="{_th}text-align:left;">PRODUTO</th>'
                                    f'<th style="{_th}text-align:left;">CÓDIGO</th>'
                                    f'<th style="{_th}text-align:right;">ANTES</th>'
                                    f'<th style="{_th}text-align:right;">RETIRADO</th>'
                                    f'<th style="{_th}text-align:right;">{"RESTA" if _com_saldo else "SALDO"}</th>'
                                    f'</tr></thead>'
                                    f'<tbody>{_rows_ret}</tbody>'
                                    f'</table>',
                                    unsafe_allow_html=True,
                                )

                        if not _ret_saldo.empty:
                            _render_ret_secao(
                                _ret_saldo, "🔵 Ainda com saldo armazenado", "var(--c-info)", True,
                            )
                        if not _ret_zero.empty:
                            _render_ret_secao(
                                _ret_zero, "⚪ Zerados pelo cooperado", "var(--c-label)", False,
                            )

                        _ret_agg = _ret_agg.drop(columns="_zerado")

                        _csv_ret = _ret_agg.rename(columns={
                            "cooperado": "COOPERADO",
                            "descricao": "PRODUTO",
                            "codigo_produto": "CODIGO",
                            "qtd_anterior": "QTD_ANTERIOR",
                            "qtd_atual": "QTD_ATUAL",
                            "qtd_retirada": "QTD_RETIRADA",
                        }).to_csv(index=False, sep=";", decimal=",")
                        _dl_col, _del_col = st.columns([1, 1])
                        with _dl_col:
                            st.download_button(
                                "⬇️ Baixar retiradas do dia (.csv)",
                                data=_csv_ret.encode("utf-8-sig"),
                                file_name=f"retiradas_{_dia_ret_str}.csv",
                                mime="text/csv",
                                key="matr480_ret_dl",
                                use_container_width=True,
                            )
                        with _del_col:
                            _conf_del_ret = st.checkbox(
                                "Confirmar exclusão do dia",
                                key="matr480_ret_del_conf",
                            )
                            if st.button(
                                "🗑️ Apagar retiradas deste dia",
                                key="matr480_ret_del_btn",
                                use_container_width=True,
                                disabled=not _conf_del_ret,
                            ):
                                if delete_retiradas_por_data(_dia_ret_str):
                                    st.success("✅ Retiradas do dia removidas.")
                                    st.rerun()
                                else:
                                    st.error("❌ Não foi possível remover as retiradas.")

        # ── Filtros ────────────────────────────────────────────────────────
        _resumo = get_materiais_resumo()
        _fc1, _fc2, _fc3 = st.columns(3)
        _fc1.metric("Parceiros", _resumo["parceiros"])
        _fc2.metric("Itens", _resumo["itens"])
        _fc3.metric("Saldo total (un.)", f"{_resumo['saldo_total']:,.2f}".replace(",", "X").replace(".", ",").replace("X", "."))

        # ── Aviso de separação pendente (considera TODOS os clientes, sem filtro) ──
        _df_mat_todos = get_materiais_terceiros(grupos_excluir=_GRUPOS_OCULTOS_PADRAO)
        if not _df_mat_todos.empty:
            _parceiros_todos = sorted(_df_mat_todos["razao_social"].dropna().unique().tolist())
            _parceiros_pendentes = cooperados_com_itens_pendentes(
                _df_mat_todos, get_materiais_separacao_itens()
            )
            if _parceiros_pendentes:
                _lista_pend = ", ".join(_parceiros_pendentes[:8])
                if len(_parceiros_pendentes) > 8:
                    _lista_pend += f" e mais {len(_parceiros_pendentes) - 8}"
                st.warning(
                    f"⚠️ **Falta separar os produtos de {len(_parceiros_pendentes)} de "
                    f"{len(_parceiros_todos)} cliente(s):** {_lista_pend}"
                )
            else:
                st.success(f"✅ Todos os {len(_parceiros_todos)} clientes já tiveram os produtos separados!")

        # Os nomes dos filtros (Armazém, Tipo, Cooperado, Produto, Visualização)
        # saíam ilegíveis quando o app tinha fundo escuro e o tema do
        # Streamlit era o claro (label branco sobre escuro, ~1.4:1). Hoje o
        # tema é escuro nas duas camadas; a regra só reforça o cinza claro.
        #
        # A tentativa anterior mirava [data-baseweb="select"], que não existe
        # mais: o selectbox do Streamlit 1.59 é react-aria (.react-aria-ComboBox),
        # não BaseWeb, então aquele CSS não casava com nada. O alvo certo é o
        # <p> dentro de label[data-testid="stWidgetLabel"].
        #
        # Só o label muda de cor. O valor selecionado fica como está: ele é
        # claro sobre a caixa escura e já se lê bem — pintá-lo de
        # azul pioraria o contraste (cairia para ~2.6:1).
        st.markdown("""<style>
.st-key-mat_armazem_sel [data-testid="stWidgetLabel"] p,
.st-key-mat_tipo_sel [data-testid="stWidgetLabel"] p,
.st-key-mat_cooperado_sel [data-testid="stWidgetLabel"] p,
.st-key-mat_busca_produto [data-testid="stWidgetLabel"] p,
.st-key-mat_modo_view [data-testid="stWidgetLabel"] p {
    color: var(--c-text-2) !important;
    font-weight: 600;
}
</style>""", unsafe_allow_html=True)
        st.markdown('<div style="margin:10px 0 6px;"></div>', unsafe_allow_html=True)
        _mf1, _mf2 = st.columns(2)
        with _mf1:
            _arm_opts = ["Todos", "01 — CAMDA", "70 — Externo"]
            _arm_sel = st.selectbox("Armazém", _arm_opts, key="mat_armazem_sel")
        with _mf2:
            _tipo_opts = ["Todos", "CLIE", "FORNEC"]
            _tipo_sel = st.selectbox("Tipo", _tipo_opts, key="mat_tipo_sel")

        _coop_lista = get_materiais_cooperados()
        _coop_opts = ["Todos"] + _coop_lista
        _coop_sel = st.selectbox(
            "Cooperado",
            _coop_opts,
            key="mat_cooperado_sel",
            help="Digite para filtrar por nome do cooperado",
        )

        if _coop_sel != "Todos":
            _prod_lista = get_materiais_descricoes_por_cooperado(_coop_sel)
        else:
            _prod_lista = get_materiais_descricoes()
        _prod_opts = ["Todos"] + _prod_lista

        # Reseta produto se o valor salvo não pertence à lista filtrada
        if st.session_state.get("mat_busca_produto", "Todos") not in _prod_opts:
            st.session_state["mat_busca_produto"] = "Todos"

        _prod_sel = st.selectbox(
            "Produto",
            _prod_opts,
            key="mat_busca_produto",
            help="Clique e digite para filtrar por nome do produto",
        )

        _modo_view = st.radio(
            "Visualização",
            ["Resumo", "Detalhado"],
            horizontal=True,
            key="mat_modo_view",
        )

        _arm_filter = None if _arm_sel == "Todos" else _arm_sel.split(" ")[0]
        _tipo_filter = None if _tipo_sel == "Todos" else _tipo_sel
        _coop_filter = None if _coop_sel == "Todos" else _coop_sel

        _df_mat = get_materiais_terceiros(
            armazem=_arm_filter,
            tipo=_tipo_filter,
            cooperado=_coop_filter,
            grupos_excluir=_GRUPOS_OCULTOS_PADRAO,
        )

        if _prod_sel != "Todos":
            _df_mat = _df_mat[_df_mat["descricao"] == _prod_sel]

        if _df_mat.empty:
            st.info(
                "Nenhum registro encontrado. "
                "Importe um relatório MATR480 usando o painel acima."
            )
        else:
            st.caption(
                f"{len(_df_mat)} linha(s) · "
                f"Armazém: {_arm_sel} · Tipo: {_tipo_sel} · Cooperado: {_coop_sel}"
            )

            _parceiros_ordenados = sorted(_df_mat["razao_social"].dropna().unique().tolist())
            _sep_itens = get_materiais_separacao_itens()

            if _modo_view == "Resumo":
                # ── Modo Resumo: tabela por parceiro ──────────────────────
                for _parceiro in _parceiros_ordenados:
                    _df_p = _df_mat[_df_mat["razao_social"] == _parceiro].copy()
                    _tot_saldo = _df_p["saldo"].sum()

                    # agrupa por produto
                    _resumo = (
                        _df_p.groupby("descricao", sort=True)["saldo"]
                        .apply(list)
                        .reset_index()
                    )
                    _resumo["linhas"] = _resumo["saldo"].apply(
                        lambda vals: " + ".join(str(int(v)) for v in vals)
                    )
                    _resumo["total"] = _resumo["saldo"].apply(sum)
                    _resumo = _resumo.sort_values("descricao")

                    # gera imagem antes do cabeçalho para colocar botão no header
                    import datetime as _dt
                    _data_hoje = _dt.date.today().strftime("%d/%m/%Y")
                    try:
                        _png_bytes = gerar_imagem_resumo_matr(_parceiro, _resumo, _data_hoje)
                        _nome_arquivo = (
                            "resumo_" + _parceiro[:30].lower()
                            .replace(" ", "_")
                            .replace("/", "-") + ".png"
                        )
                        _img_ok = True
                    except Exception as _e:
                        _img_ok = False
                        _img_err = _e

                    _produtos_p = _resumo["descricao"].tolist()
                    _n_sep_p = sum(
                        1 for _p in _produtos_p if (_parceiro, _p) in _sep_itens
                    )
                    _ja_separado = bool(_produtos_p) and _n_sep_p == len(_produtos_p)
                    # Cabeçalho por situação: separado neutro, parcial em
                    # amarelo-claro com selo, falta separar em vermelho-claro.
                    _parcial = bool(_n_sep_p) and not _ja_separado
                    _cor_borda = (
                        "#4CC38A" if _ja_separado
                        else ("#F2B705" if _n_sep_p else "#FF5A5A")
                    )
                    _bg_header = (
                        "var(--c-surface-2)" if _ja_separado
                        else ("rgba(242,183,5,0.16)" if _parcial else "var(--c-crit-soft)")
                    )
                    if _ja_separado:
                        _status_txt = (
                            '<span style="color:var(--c-ok);font-weight:700;">✅ Separado</span>'
                        )
                    elif _n_sep_p:
                        _status_txt = (
                            f'<span style="display:inline-block;background:#F2B705;color:#111111;'
                            f'font-weight:800;font-size:0.68rem;letter-spacing:.06em;'
                            f'padding:2px 9px;border-radius:999px;margin-right:6px;">PARCIAL</span>'
                            f'<span style="color:#F2B705;font-weight:700;">'
                            f'{_n_sep_p}/{len(_produtos_p)} separado(s)</span>'
                        )
                    else:
                        _status_txt = (
                            '<span style="color:var(--c-crit);font-weight:700;">⚠️ Falta separar</span>'
                        )

                    # cabeçalho do parceiro com checkbox de separação e botão de download
                    _col_header, _col_chk, _col_btn = st.columns([7, 2, 1])
                    with _col_header:
                        st.markdown(
                            f'<div style="margin:18px 0 6px;padding:8px 14px;'
                            f'background:{_bg_header};border-left:4px solid {_cor_borda};border-radius:12px;">'
                            f'<span style="color:var(--c-text);font-weight:700;font-size:0.9rem;">🏢 {_parceiro}</span>'
                            f'<span style="color:var(--c-muted);font-size:0.73rem;margin-left:10px;">'
                            f'{len(_resumo)} produto(s) · '
                            f'Saldo total: <b style="color:var(--c-text)">{_tot_saldo:,.0f}</b> un. · '
                            f'{_status_txt}'
                            f'</span></div>',
                            unsafe_allow_html=True,
                        )
                    with _col_chk:
                        render_checkbox_separado(
                            "Separei tudo", _ja_separado,
                            key=f"mat_sep_resumo_{_parceiro}",
                            ao_mudar=(
                                lambda v, _p=_parceiro, _lst=_produtos_p:
                                set_materiais_separado(_p, v, _lst)
                            ),
                            help="Marca ou desmarca todos os produtos deste cooperado de uma vez",
                        )
                    with _col_btn:
                        if _img_ok:
                            import base64 as _b64mod
                            _b64 = _b64mod.b64encode(_png_bytes).decode()
                            st.markdown(
                                f'<div style="margin-top:22px;text-align:right;">'
                                f'<a href="data:image/png;base64,{_b64}" download="{_nome_arquivo}" '
                                f'title="Baixar resumo (imagem)" '
                                f'style="color:var(--c-faint);font-size:0.75rem;text-decoration:none;'
                                f'border:1px solid var(--c-line-2);border-radius:4px;padding:2px 6px;'
                                f'background:transparent;">📥</a></div>',
                                unsafe_allow_html=True,
                            )

                    # tabela: uma linha por produto, com checkbox de separação
                    _hc1, _hc2, _hc3, _hc4 = st.columns([0.7, 5, 2, 1.8])
                    _hc1.markdown(
                        '<div style="color:var(--c-muted);font-size:0.72rem;font-weight:600;'
                        'padding:6px 0 0 2px;">SEP.</div>', unsafe_allow_html=True)
                    _hc2.markdown(
                        '<div style="color:var(--c-muted);font-size:0.72rem;font-weight:600;'
                        'padding:6px 0 0;">PRODUTO</div>', unsafe_allow_html=True)
                    _hc3.markdown(
                        '<div style="color:var(--c-muted);font-size:0.72rem;font-weight:600;'
                        'padding:6px 0 0;">LINHAS (SALDO)</div>', unsafe_allow_html=True)
                    _hc4.markdown(
                        '<div style="color:var(--c-muted);font-size:0.72rem;font-weight:600;'
                        'padding:6px 0 0;text-align:right;">TOTAL</div>',
                        unsafe_allow_html=True)

                    for _, _r in _resumo.iterrows():
                        _prod_nome_r = _r["descricao"]
                        _item_sep = (_parceiro, _prod_nome_r) in _sep_itens
                        _rc1, _rc2, _rc3, _rc4 = st.columns(
                            [0.7, 5, 2, 1.8], vertical_alignment="center",
                        )
                        with _rc1:
                            render_checkbox_separado(
                                f"Separado — {_prod_nome_r}", _item_sep,
                                key=f"mat_sep_item_{_parceiro}|{_prod_nome_r}",
                                ao_mudar=(
                                    lambda v, _p=_parceiro, _prod=_prod_nome_r,
                                    _lst=_produtos_p:
                                    set_materiais_separado_item(_p, _prod, v, _lst)
                                ),
                                label_visibility="collapsed",
                            )
                        _cor_prod = "#4CC38A" if _item_sep else "var(--c-text)"
                        _rc2.markdown(
                            f'<div style="color:{_cor_prod};font-size:0.84rem;">'
                            f'{"✅ " if _item_sep else ""}{_prod_nome_r}</div>',
                            unsafe_allow_html=True,
                        )
                        _rc3.markdown(
                            f'<div style="color:var(--c-text-2);font-size:0.78rem;">{_r["linhas"]}</div>',
                            unsafe_allow_html=True,
                        )
                        _rc4.markdown(
                            f'<div style="color:{"#4CC38A" if _item_sep else "#FF5A5A"};'
                            f'font-weight:700;font-size:0.84rem;text-align:right;">'
                            f'{int(_r["total"]):,} un.</div>',
                            unsafe_allow_html=True,
                        )

            else:
                # ── Modo Detalhado: cards individuais ─────────────────────
                for _parceiro in _parceiros_ordenados:
                    _df_p = _df_mat[_df_mat["razao_social"] == _parceiro].copy()
                    _tot_saldo = _df_p["saldo"].sum()
                    _n_itens = len(_df_p)

                    _produtos_p = sorted(_df_p["descricao"].dropna().unique().tolist())
                    _n_sep_p = sum(
                        1 for _p in _produtos_p if (_parceiro, _p) in _sep_itens
                    )
                    _ja_separado = bool(_produtos_p) and _n_sep_p == len(_produtos_p)
                    # Cabeçalho por situação: separado neutro, parcial em
                    # amarelo-claro com selo, falta separar em vermelho-claro.
                    _parcial = bool(_n_sep_p) and not _ja_separado
                    _cor_borda = (
                        "#4CC38A" if _ja_separado
                        else ("#F2B705" if _n_sep_p else "#FF5A5A")
                    )
                    _bg_header = (
                        "var(--c-surface-2)" if _ja_separado
                        else ("rgba(242,183,5,0.16)" if _parcial else "var(--c-crit-soft)")
                    )
                    if _ja_separado:
                        _status_txt = (
                            '<span style="color:var(--c-ok);font-weight:700;">✅ Separado</span>'
                        )
                    elif _n_sep_p:
                        _status_txt = (
                            f'<span style="display:inline-block;background:#F2B705;color:#111111;'
                            f'font-weight:800;font-size:0.68rem;letter-spacing:.06em;'
                            f'padding:2px 9px;border-radius:999px;margin-right:6px;">PARCIAL</span>'
                            f'<span style="color:#F2B705;font-weight:700;">'
                            f'{_n_sep_p}/{len(_produtos_p)} separado(s)</span>'
                        )
                    else:
                        _status_txt = (
                            '<span style="color:var(--c-crit);font-weight:700;">⚠️ Falta separar</span>'
                        )

                    _col_header_d, _col_chk_d = st.columns([8, 2])
                    with _col_header_d:
                        st.markdown(
                            f'<div style="margin:14px 0 4px;padding:8px 14px;'
                            f'background:{_bg_header};border-left:4px solid {_cor_borda};border-radius:12px;">'
                            f'<span style="color:var(--c-text);font-weight:700;font-size:0.88rem;">🏢 {_parceiro}</span>'
                            f'<span style="color:var(--c-muted);font-size:0.72rem;margin-left:10px;">'
                            f'{_n_itens} item(s) · '
                            f'Saldo: <b style="color:var(--c-text)">{_tot_saldo:,.0f}</b> un. · '
                            f'{_status_txt}'
                            f'</span></div>',
                            unsafe_allow_html=True,
                        )
                    with _col_chk_d:
                        render_checkbox_separado(
                            "Separei tudo", _ja_separado,
                            key=f"mat_sep_detalhado_{_parceiro}",
                            ao_mudar=(
                                lambda v, _p=_parceiro, _lst=_produtos_p:
                                set_materiais_separado(_p, v, _lst)
                            ),
                            help=(
                                "Marca ou desmarca todos os produtos deste cooperado. "
                                "Para marcar produto a produto, use a visualização Resumo."
                            ),
                        )

                    for _, _mrow in _df_p.iterrows():
                        _saldo_cor = "#FF5A5A" if _mrow["saldo"] > 0 else "#4CC38A"
                        _tm_label = "📤 Saída" if _mrow["tm"] == "D" else "📥 Entrada"
                        _item_sep_d = (_parceiro, _mrow["descricao"]) in _sep_itens
                        _sel_prod_d = (
                            '<span style="color:var(--c-ok);font-size:0.72rem;'
                            'margin-left:8px;">✅ separado</span>'
                            if _item_sep_d else
                            '<span style="color:var(--c-warn-ink);font-size:0.72rem;'
                            'margin-left:8px;">⚠️ falta separar</span>'
                        )
                        st.markdown(
                            f'<div style="background:var(--c-surface-2);border:1px solid var(--c-line);'
                            f'border-left:3px solid {"#4CC38A88" if _item_sep_d else "#FFB02088"};'
                            f'border-radius:6px;'
                            f'padding:8px 12px;margin-bottom:3px;font-size:0.8rem;">'
                            f'<div style="display:flex;justify-content:space-between;align-items:center;">'
                            f'<span style="color:var(--c-text);font-weight:600;">{_mrow["descricao"]}'
                            f'{_sel_prod_d}</span>'
                            f'<span style="color:{_saldo_cor};font-weight:700;">'
                            f'Saldo: {_mrow["saldo"]:,.0f} un.</span></div>'
                            f'<div style="margin-top:4px;display:flex;gap:14px;flex-wrap:wrap;color:var(--c-muted);">'
                            f'<span>Cod: <b style="color:var(--c-text-2)">{_mrow["codigo_produto"]}</b></span>'
                            f'<span>Arm: <b style="color:var(--c-text-2)">{_mrow["armazem"]}</b></span>'
                            f'<span>Doc: <b style="color:var(--c-text-2)">{_mrow["doc_origin"]}</b></span>'
                            f'<span>Emissão: <b style="color:var(--c-text-2)">{_mrow["dt_emissao"]}</b></span>'
                            f'<span>Orig: <b style="color:var(--c-text-2)">{_mrow["qtd_original"]:,.0f}</b> '
                            f'→ Entregue: <b style="color:var(--c-text-2)">{_mrow["qtd_entregue"]:,.0f}</b></span>'
                            f'<span style="color:var(--c-muted)">{_tm_label}</span>'
                            f'</div></div>',
                            unsafe_allow_html=True,
                        )

        # ── Importar PDF ───────────────────────────────────────────────────
        st.markdown('<div style="margin-top:32px;"></div>', unsafe_allow_html=True)
        with st.expander("📥 Importar relatório PDF (MATR480)", expanded=False):
            _up_pdf = st.file_uploader(
                "Selecione o arquivo PDF do MATR480",
                type=["pdf"],
                key="matr480_upload",
            )
            _data_ref_inp = st.text_input(
                "Data de referência (YYYY-MM-DD)",
                value=datetime.now(tz=_BRT).strftime("%Y-%m-%d"),
                key="matr480_data_ref",
            )
            _col_imp1, _col_imp2, _col_imp3 = st.columns([2, 1, 1])
            with _col_imp1:
                _btn_import = st.button(
                    "📤 Processar e importar", key="matr480_import_btn",
                    use_container_width=True,
                )
            with _col_imp2:
                _btn_clear = st.button(
                    "🗑️ Limpar referência", key="matr480_clear_btn",
                    use_container_width=True,
                    help="Remove todos os registros da data de referência informada",
                )
            with _col_imp3:
                _btn_diag = st.button(
                    "🔍 Diagnóstico", key="matr480_diag_btn",
                    use_container_width=True,
                    help="Mostra o texto bruto extraído do PDF para depuração",
                )

            if _btn_clear and _data_ref_inp:
                if delete_materiais_por_referencia(_data_ref_inp.strip()):
                    st.success(f"✅ Registros de {_data_ref_inp} removidos.")
                    st.rerun()

            # ── Diagnóstico: exibe texto bruto extraído ─────────────────
            if _btn_diag and _up_pdf is not None:
                try:
                    import pdfplumber as _plb
                    from io import BytesIO as _BIO
                    _pdf_bytes_d = _up_pdf.read()
                    _diag_lines: list[str] = []
                    with _plb.open(_BIO(_pdf_bytes_d)) as _pdf_d:
                        for _pnum, _pg in enumerate(_pdf_d.pages, 1):
                            _diag_lines.append(f"══ Página {_pnum} ══")
                            _txt = _pg.extract_text(x_tolerance=3, y_tolerance=3) or ""
                            _diag_lines.extend(_txt.splitlines())
                    st.session_state["matr480_diag"] = _diag_lines
                    st.session_state["matr480_diag_bytes"] = _pdf_bytes_d
                except ImportError:
                    st.error("❌ pdfplumber não instalado.")
                except Exception as _ex:
                    st.error(f"❌ Erro no diagnóstico: {_ex}")

            if st.session_state.get("matr480_diag"):
                _all_lines = st.session_state["matr480_diag"]
                st.markdown(
                    f"**🔍 Texto extraído — {len(_all_lines)} linhas** "
                    f"(primeiras 300 mostradas abaixo, todas no arquivo de download)",
                )
                # Download completo
                _diag_txt = "\n".join(_all_lines)
                st.download_button(
                    "⬇️ Baixar texto completo (.txt)",
                    data=_diag_txt.encode("utf-8"),
                    file_name="matr480_diagnostico.txt",
                    mime="text/plain",
                    key="matr480_diag_dl",
                )
                # Preview das primeiras 300 linhas
                st.code("\n".join(_all_lines[:300]), language=None)
                if st.button("✖️ Fechar diagnóstico", key="matr480_diag_close"):
                    del st.session_state["matr480_diag"]
                    st.rerun()

            if _btn_import and _up_pdf is not None:
                try:
                    from matr480_parser import parse_matr480 as _parse_matr
                    with st.spinner("Processando PDF…"):
                        _pdf_bytes = _up_pdf.read()
                        _records, _warns = _parse_matr(
                            _pdf_bytes,
                            data_referencia=_data_ref_inp.strip() or None,
                            debug=True,
                        )
                    if _records:
                        _ins, _rem, _ret = upsert_materiais_terceiros(
                            _records, _data_ref_inp.strip()
                        )
                        _rem_txt = f" ({_rem} anteriores substituídos)" if _rem else ""
                        st.success(
                            f"✅ {_ins} registros importados{_rem_txt}."
                        )
                        if _ret:
                            st.info(
                                f"📤 {_ret} retirada(s) detectada(s) ao comparar com o "
                                f"relatório anterior. Veja em **📤 Retiradas dos cooperados**."
                            )
                    else:
                        st.warning(
                            "⚠️ Nenhuma movimentação encontrada no PDF. "
                            "Use o botão **🔍 Diagnóstico** para ver o texto extraído "
                            "e verificar o formato do relatório."
                        )
                    if _warns:
                        with st.expander(f"⚠️ {len(_warns)} aviso(s) de parse", expanded=True):
                            for _w in _warns:
                                st.caption(_w)
                    st.rerun()
                except ImportError:
                    st.error(
                        "❌ pdfplumber não está instalado. "
                        "Adicione `pdfplumber` ao requirements.txt e reinicie."
                    )
                except Exception as _ex:
                    import traceback as _tb
                    st.error(f"❌ Erro ao processar PDF: {_ex}")
                    st.code(_tb.format_exc(), language="python")


    # ── TAB: COBERTURA DE ESTOQUE ─────────────────────────────────────────────
    if _dash_tab == _TAB_COBERTURA:
        build_cobertura_tab(get_cobertura_estoque())


    # ── TAB: MURAL ──────────────────────────────────────────────────────────
    if _dash_tab == _TAB_MURAL:
        _mural_rows = get_mural_recados()
        _render_mural_tab(TURSO_DATABASE_URL, TURSO_AUTH_TOKEN, _mural_rows)


    if _dash_tab == _TAB_CICLICO:
        _render_ciclico_tab(get_db, _using_cloud, sync_db, build_css_treemap, sort_categorias, get_current_stock, short_name,
                            get_divergencias=get_divergencias, get_historico_divergencias=get_historico_divergencias)

    # ══════════════════════════════════════════════════════════════════════════
    # TAB HISTÓRICO DE CONTAGEM — lista por dia das contagens do inventário cíclico
    # ══════════════════════════════════════════════════════════════════════════
    if _dash_tab == _TAB_HIST_CONTAGEM:
        _render_historico_contagem_tab(get_db)

    # ══════════════════════════════════════════════════════════════════════════
    # TAB ENTRADAS — Histórico de produtos que entraram no estoque
    # ══════════════════════════════════════════════════════════════════════════
    if _dash_tab == _TAB_ENTRADAS:
        st.markdown("""
        <style>
        .ent-kpi-row{display:flex;gap:8px;margin-bottom:12px;flex-wrap:wrap;}
        .ent-kpi{flex:1;min-width:90px;background:linear-gradient(135deg,var(--c-surface),var(--c-surface-2));
                 border:1px solid var(--c-line);border-radius:10px;padding:8px 10px;text-align:center;}
        .ent-kpi-v{font-family:'IBM Plex Mono',monospace;font-size:1.15rem;font-weight:700;color:var(--c-ok);}
        .ent-kpi-v.amber{color:var(--c-warn-ink);}
        .ent-kpi-l{font-size:0.58rem;color:var(--c-muted);text-transform:uppercase;letter-spacing:1px;margin-top:2px;}
        .ent-section{font-size:0.72rem;font-weight:700;text-transform:uppercase;letter-spacing:1.5px;
                     color:var(--c-muted);margin:14px 0 5px;padding:0 2px;border-bottom:1px solid var(--c-line);padding-bottom:4px;}
        .ent-row{background:rgba(255,255,255,.02);border:1px solid rgba(255,255,255,.05);
                 border-radius:8px;padding:7px 10px;margin-bottom:3px;
                 display:flex;align-items:center;gap:8px;flex-wrap:wrap;}
        .ent-prod{font-weight:600;font-size:0.83rem;color:var(--c-text);flex:1;min-width:160px;}
        .ent-cod{font-family:'IBM Plex Mono',monospace;font-size:0.70rem;color:var(--c-muted);min-width:75px;}
        .ent-delta{font-family:'IBM Plex Mono',monospace;font-size:0.85rem;font-weight:700;
                   color:var(--c-ok);min-width:55px;text-align:right;}
        .ent-qty{font-family:'IBM Plex Mono',monospace;font-size:0.72rem;color:var(--c-text-2);min-width:100px;text-align:right;}
        .ent-date{font-size:0.67rem;color:var(--c-muted);min-width:88px;text-align:right;}
        .ent-badge{display:inline-block;padding:2px 8px;border-radius:20px;font-size:0.63rem;font-weight:700;}
        .ent-pend{background:rgba(255,176,32,.12);color:var(--c-warn-ink);border:1px solid rgba(255,176,32,.3);}
        .ent-verif{background:rgba(76,195,138,.10);color:var(--c-ok);border:1px solid rgba(76,195,138,.25);}
        .ent-manual{background:rgba(255,255,255,.06);color:var(--c-text-2);border:1px solid var(--c-line-2);}
        .ent-delta.ent-neg{color:var(--c-purple);}
        </style>
        """, unsafe_allow_html=True)

        st.markdown(
            '<div style="font-size:1.05rem;font-weight:700;color:var(--c-text);margin-bottom:10px;">'
            '📥📤 Movimentações de Estoque</div>',
            unsafe_allow_html=True,
        )
        if _n_entradas_pending > 0:
            st.info(f"🟢 {_n_entradas_pending} aumento(s) de estoque recente(s) — veja o alerta no topo do dashboard. Os produtos que entraram também vão para a 📋 Contagem para conferência física.")
        if _al_transf:
            st.info(f"🔄 {len(_al_transf)} saída(s) sem venda associada — possível(is) transferência(s); veja a seção 📤 abaixo. Os produtos também entraram na 📋 Contagem para conferência física.")

        # ── Filtros ──────────────────────────────────────────────────────────
        _ent_c1, _ent_c2 = st.columns([3, 1])
        with _ent_c1:
            _ent_search = st.text_input(
                "Buscar produto", key="ent_search",
                placeholder="Nome ou código…", label_visibility="collapsed",
            )
        with _ent_c2:
            _ent_periodo = st.selectbox(
                "Período", ["Hoje", "7 dias", "30 dias", "90 dias", "Tudo"],
                key="ent_periodo", label_visibility="collapsed",
            )

        _hoje_ent = datetime.now(tz=_BRT).date()
        _dias_map = {"Hoje": 0, "7 dias": 7, "30 dias": 30, "90 dias": 90, "Tudo": 3650}
        _dias_ent = _dias_map[_ent_periodo]
        _corte_ent = (_hoje_ent - timedelta(days=_dias_ent)).isoformat()

        # ── Carregar variacao_estoque (entradas = _SQL_ENTRADA > 0) ──────────
        # Entrada = saldo novo − anterior + vendas do período entre os uploads:
        # chegou 100 e vendeu 30 no meio do caminho aparece como +100, não +70.
        try:
            _sql_var = (
                f"SELECT codigo, produto, qtd_anterior, qtd_atual, {_SQL_ENTRADA}, detectado_em, status, "
                f"COALESCE(vendido_periodo, 0) FROM variacao_estoque WHERE {_SQL_ENTRADA} > 0"
            )
            if _dias_ent < 3650:
                _sql_var += f" AND detectado_em >= '{_corte_ent}'"
            _sql_var += " ORDER BY detectado_em DESC LIMIT 400"
            _rows_var = get_db().execute(_sql_var).fetchall()
            _df_var = pd.DataFrame(
                _rows_var,
                columns=["codigo", "produto", "qtd_anterior", "qtd_atual", "delta", "detectado_em", "status", "vendido"],
            )
        except Exception as _e_db:
            _avisar_erro_banco('entradas e saídas (Movimentações)', _e_db)
            _df_var = pd.DataFrame(columns=["codigo", "produto", "qtd_anterior", "qtd_atual", "delta", "detectado_em", "status", "vendido"])

        # ── Carregar lancamentos_manuais ─────────────────────────────────────
        try:
            _sql_lanc = (
                "SELECT codigo, produto, categoria, tipo, quantidade, motivo, registrado_em "
                "FROM lancamentos_manuais"
            )
            if _dias_ent < 3650:
                _sql_lanc += f" WHERE registrado_em >= '{_corte_ent}'"
            _sql_lanc += " ORDER BY registrado_em DESC LIMIT 400"
            _rows_lanc = get_db().execute(_sql_lanc).fetchall()
            _df_lanc = pd.DataFrame(
                _rows_lanc,
                columns=["codigo", "produto", "categoria", "tipo", "quantidade", "motivo", "registrado_em"],
            )
        except Exception as _e_db:
            _avisar_erro_banco('lançamentos manuais (Movimentações)', _e_db)
            _df_lanc = pd.DataFrame(columns=["codigo", "produto", "categoria", "tipo", "quantidade", "motivo", "registrado_em"])

        # ── Filtro de busca ──────────────────────────────────────────────────
        if _ent_search.strip():
            _s = _ent_search.strip().lower()
            if not _df_var.empty:
                _mask_var = (
                    _df_var["produto"].str.lower().str.contains(_s, na=False) |
                    _df_var["codigo"].str.lower().str.contains(_s, na=False)
                )
                _df_var = _df_var[_mask_var]
            if not _df_lanc.empty:
                _mask_lanc = (
                    _df_lanc["produto"].str.lower().str.contains(_s, na=False) |
                    _df_lanc["codigo"].str.lower().str.contains(_s, na=False)
                )
                _df_lanc = _df_lanc[_mask_lanc]

        # ── KPIs ─────────────────────────────────────────────────────────────
        _hoje_str = _hoje_ent.isoformat()
        _7d_str   = (_hoje_ent - timedelta(days=7)).isoformat()
        _30d_str  = (_hoje_ent - timedelta(days=30)).isoformat()

        def _ent_count(df, col, desde):
            if df.empty:
                return 0
            return int((df[col].str[:10] >= desde).sum())

        try:
            _kpi_var_hoje  = get_db().execute(f"SELECT COUNT(*) FROM variacao_estoque WHERE {_SQL_ENTRADA}>0 AND detectado_em>=?", (_hoje_str,)).fetchone()[0]
            _kpi_var_7d    = get_db().execute(f"SELECT COUNT(*) FROM variacao_estoque WHERE {_SQL_ENTRADA}>0 AND detectado_em>=?", (_7d_str,)).fetchone()[0]
            _kpi_var_30d   = get_db().execute(f"SELECT COUNT(*) FROM variacao_estoque WHERE {_SQL_ENTRADA}>0 AND detectado_em>=?", (_30d_str,)).fetchone()[0]
            _kpi_pend      = get_db().execute(f"SELECT COUNT(*) FROM variacao_estoque WHERE {_SQL_ENTRADA}>0 AND status='pendente'").fetchone()[0]
            _kpi_lanc_30d  = get_db().execute("SELECT COUNT(*) FROM lancamentos_manuais WHERE registrado_em>=?", (_30d_str,)).fetchone()[0]
        except Exception:
            _kpi_var_hoje = _kpi_var_7d = _kpi_var_30d = _kpi_pend = _kpi_lanc_30d = 0

        _pend_cls = "amber" if _kpi_pend > 0 else ""
        st.markdown(
            f'<div class="ent-kpi-row">'
            f'<div class="ent-kpi"><div class="ent-kpi-v">{_kpi_var_hoje}</div>'
            f'<div class="ent-kpi-l">Entradas hoje</div></div>'
            f'<div class="ent-kpi"><div class="ent-kpi-v">{_kpi_var_7d}</div>'
            f'<div class="ent-kpi-l">Últimos 7 dias</div></div>'
            f'<div class="ent-kpi"><div class="ent-kpi-v">{_kpi_var_30d}</div>'
            f'<div class="ent-kpi-l">Últimos 30 dias</div></div>'
            f'<div class="ent-kpi"><div class="ent-kpi-v {_pend_cls}">{_kpi_pend}</div>'
            f'<div class="ent-kpi-l">Pendentes verificação</div></div>'
            f'<div class="ent-kpi"><div class="ent-kpi-v">{_kpi_lanc_30d}</div>'
            f'<div class="ent-kpi-l">Lançamentos (30d)</div></div>'
            f'</div>',
            unsafe_allow_html=True,
        )

        # ── Botão marcar pendentes como verificados ───────────────────────────
        if _kpi_pend > 0:
            if st.button(f"✅ Marcar {_kpi_pend} entrada(s) pendente(s) como verificadas", key="ent_limpar_pend"):
                n_ok = limpar_variacoes_pendentes()
                st.success(f"✅ {n_ok} entrada(s) marcada(s) como verificada(s).")
                st.rerun()

        # ── Seção: Variações de Estoque (entradas automáticas) ────────────────
        st.markdown('<div class="ent-section">📊 Variações Detectadas (Upload de Estoque)</div>', unsafe_allow_html=True)

        if _df_var.empty:
            st.markdown(
                '<div style="color:var(--c-muted);font-size:0.82rem;padding:8px 0;">Nenhuma entrada detectada no período.</div>',
                unsafe_allow_html=True,
            )
        else:
            _html_var = []
            for _, _rv in _df_var.iterrows():
                _nome_v = short_name(_rv["produto"])
                _data_v = str(_rv["detectado_em"])[:16].replace("T", " ")
                _badge_v = (
                    '<span class="ent-badge ent-pend">pendente</span>'
                    if _rv["status"] == "pendente"
                    else '<span class="ent-badge ent-verif">verificado</span>'
                )
                _qty_info = f'{int(_rv["qtd_anterior"])} → {int(_rv["qtd_atual"])}'
                _vend_v = int(_rv["vendido"] or 0)
                _vend_info = (
                    f'<span class="ent-qty">venda período: {_vend_v}</span>' if _vend_v > 0 else ""
                )
                _html_var.append(
                    f'<div class="ent-row">'
                    f'<span class="ent-cod">{_rv["codigo"]}</span>'
                    f'<span class="ent-prod">{_nome_v}</span>'
                    f'<span class="ent-qty">{_qty_info}</span>'
                    f'<span class="ent-delta">+{int(_rv["delta"])}</span>'
                    f'{_vend_info}'
                    f'<span class="ent-date">{_data_v}</span>'
                    f'{_badge_v}'
                    f'</div>'
                )
            st.markdown("".join(_html_var), unsafe_allow_html=True)

        # ── Seção: Saídas sem venda (possíveis transferências) ────────────────
        st.markdown('<div class="ent-section">📤 Saídas sem venda (possíveis transferências)</div>', unsafe_allow_html=True)

        try:
            _grupos_saida = checar_saidas_sem_venda(apenas_pendentes=False)
        except Exception:
            _grupos_saida = []
        if _dias_ent < 3650:
            _grupos_saida = [g for g in _grupos_saida if g["dia"] >= _corte_ent]
        if _ent_search.strip():
            _s_out = _ent_search.strip().lower()
            _grupos_saida = [
                g for g in _grupos_saida
                if _s_out in str(g["produto"]).lower() or _s_out in str(g["codigo"]).lower()
            ]

        if not _grupos_saida:
            st.markdown(
                '<div style="color:var(--c-muted);font-size:0.82rem;padding:8px 0;">Nenhuma saída sem venda no período.</div>',
                unsafe_allow_html=True,
            )
        else:
            _html_saida = []
            for _gs in _grupos_saida:
                _nome_s = short_name(_gs["produto"])
                for _ls in _gs["linhas"]:
                    _data_s = str(_ls["detectado_em"])[:16].replace("T", " ")
                    _badge_s = (
                        '<span class="ent-badge ent-pend">pendente</span>'
                        if _ls["status"] == "pendente"
                        else '<span class="ent-badge ent-verif">verificado</span>'
                    )
                    _html_saida.append(
                        f'<div class="ent-row">'
                        f'<span class="ent-cod">{_gs["codigo"]}</span>'
                        f'<span class="ent-prod">{_nome_s}</span>'
                        f'<span class="ent-qty">{int(_ls["qtd_anterior"])} → {int(_ls["qtd_atual"])}</span>'
                        f'<span class="ent-delta ent-neg">{int(_ls["delta"])}</span>'
                        f'<span class="ent-qty">venda período: {int(_gs["vendido"])}</span>'
                        f'<span class="ent-date">{_data_s}</span>'
                        f'{_badge_s}'
                        f'</div>'
                    )
            st.markdown("".join(_html_saida), unsafe_allow_html=True)

        # ── Seção: Lançamentos Manuais ────────────────────────────────────────
        st.markdown('<div class="ent-section">📋 Lançamentos Manuais</div>', unsafe_allow_html=True)

        if _df_lanc.empty:
            st.markdown(
                '<div style="color:var(--c-muted);font-size:0.82rem;padding:8px 0;">Nenhum lançamento no período.</div>',
                unsafe_allow_html=True,
            )
        else:
            _html_lanc = []
            for _, _rl in _df_lanc.iterrows():
                _nome_l = short_name(_rl["produto"])
                _data_l = str(_rl["registrado_em"])[:16].replace("T", " ")
                _motivo_l = f' — {_hx(_rl["motivo"])}' if _rl.get("motivo", "").strip() else ""
                _html_lanc.append(
                    f'<div class="ent-row">'
                    f'<span class="ent-cod">{_rl["codigo"]}</span>'
                    f'<span class="ent-prod">{_hx(_nome_l)}{_motivo_l}</span>'
                    f'<span class="ent-badge ent-manual">{_rl["tipo"]}</span>'
                    f'<span class="ent-delta">+{int(_rl["quantidade"])}</span>'
                    f'<span class="ent-date">{_data_l}</span>'
                    f'</div>'
                )
            st.markdown("".join(_html_lanc), unsafe_allow_html=True)


    # ══════════════════════════════════════════════════════════════════════════
    # TAB ETIQUETAS — folhas A4 com QR code para colar nos racks do galpão
    # As etiquetas são lidas pelo app Flutter do galpão; o QR carrega apenas o
    # código, em texto puro. Aba somente leitura.
    # ══════════════════════════════════════════════════════════════════════════
    if _dash_tab == _TAB_ETIQUETAS:
        _render_etiquetas_tab(get_db)


# ── Upload Section ───────────────────────────────────────────────────────────
with st.expander("📤 Upload de Planilha", expanded=not has_mestre):

    if not st.session_state.admin_unlocked:
        # ── Portão de senha ──────────────────────────────────────────────
        st.markdown(
            '<div style="text-align:center;padding:20px 16px 12px;">'
            '<div style="font-size:2.2rem;margin-bottom:6px;">🔒</div>'
            '<div style="font-size:1rem;font-weight:600;color:var(--c-text);margin-bottom:4px;">Área Protegida</div>'
            '<div style="font-size:0.8rem;color:var(--c-muted);">'
            'Digite a senha de edição para fazer uploads ou alterar o estoque.'
            '</div></div>',
            unsafe_allow_html=True,
        )
        _col_pwd, _col_btn = st.columns([3, 1])
        with _col_pwd:
            _edit_pwd = st.text_input(
                "Senha edição", type="password",
                placeholder="🔑 Senha de edição",
                label_visibility="collapsed",
                key="edit_pwd_input",
            )
        with _col_btn:
            if st.button("🔓 Entrar", type="primary", key="btn_edit_unlock", use_container_width=True):
                if _senha_confere(_edit_pwd, EDIT_PASSWORD):
                    st.session_state.admin_unlocked = True
                    st.rerun()
                elif not EDIT_PASSWORD:
                    st.error("⚠️ Senha de edição não configurada. Defina **CAMDA_EDIT_PASSWORD** nos Secrets do app.")
                else:
                    st.error("❌ Senha incorreta")
    else:
        if st.session_state.get("_upload_success_msg"):
            st.success(st.session_state["_upload_success_msg"])
            st.session_state["_upload_success_msg"] = None
        # ── Botão para bloquear novamente ────────────────────────────────
        _col_relock, _ = st.columns([1, 5])
        with _col_relock:
            if st.button("🔒 Bloquear", key="btn_relock"):
                st.session_state.admin_unlocked = False
                st.rerun()

        if not has_mestre:
            st.info("👋 Nenhum estoque cadastrado. Faça o upload da planilha mestre para começar.")

        opcao_mestre = "MESTRE (carga completa)" if not has_mestre else "MESTRE (substituir tudo)"
        opcao_parcial_vendas = "Parcial (vendas)"
        opcao_parcial_estoque = "Parcial (estoque)"
        upload_mode = st.radio(
            "Tipo de Upload",
            [opcao_mestre, opcao_parcial_vendas, opcao_parcial_estoque],
            index=0 if not has_mestre else 1,
            horizontal=True,
            label_visibility="collapsed",
        )
        is_mestre_upload = "MESTRE" in upload_mode
        is_parcial_estoque = upload_mode == opcao_parcial_estoque

        if is_mestre_upload:
            st.warning("⚠️ Este upload **substitui todo o estoque**. Use para carga inicial ou recomeçar do zero.")
            data_planilha = datetime.now(tz=_BRT).date()
        elif is_parcial_estoque:
            st.info("Atualiza apenas a quantidade dos produtos da planilha. Não mexe em vendas, observações nem reposição.")
            data_planilha = datetime.now(tz=_BRT).date()
        else:
            st.caption("Atualiza apenas os produtos da planilha. Os demais permanecem inalterados.")
            data_planilha = st.date_input(
                "📅 Data da planilha",
                value=datetime.now(tz=_BRT).date(),
                max_value=datetime.now(tz=_BRT).date(),
                help="Selecione a data a que esta planilha se refere. Use quando a planilha é de um dia anterior ao de hoje.",
            )

        uploaded = st.file_uploader("Planilha XLSX", type=["xlsx", "xls"], label_visibility="collapsed", key="upload_main")

        if uploaded:
            # Parseia UMA VEZ e guarda no session_state
            # Inclui upload_mode no file_id para re-parsear se o tipo mudar
            file_id = f"{uploaded.name}_{uploaded.size}_{upload_mode}"
            if st.session_state.processed_file != file_id:
                if is_parcial_estoque:
                    try:
                        df_raw = pd.read_excel(uploaded, sheet_name=0, header=None)
                        ok, result = parse_parcial_estoque(df_raw)
                        zerados = []
                    except Exception as e:
                        ok, result, zerados = False, f"Erro ao ler arquivo: {_msg_erro_banco(e)}", []
                else:
                    ok, result, zerados = read_excel_to_records(uploaded)
                # Produtos que sumiram da planilha: calculado junto com o parse
                # (fica em cache pelo file_id) para não varrer o mestre a cada
                # rerun do expander.
                _ausentes = []
                if ok and is_parcial_estoque:
                    try:
                        _ausentes = detectar_ausentes_na_planilha(result, get_db())
                    except Exception as _e_db:
                        _avisar_erro_banco('produtos ausentes na planilha', _e_db)
                        _ausentes = []
                st.session_state["_parsed_ok"] = ok
                st.session_state["_parsed_result"] = result
                st.session_state["_parsed_zerados"] = zerados
                st.session_state["_parsed_ausentes"] = _ausentes
                st.session_state.processed_file = file_id

            ok = st.session_state.get("_parsed_ok", False)
            result = st.session_state.get("_parsed_result")
            zerados = st.session_state.get("_parsed_zerados", [])

            if ok:
                records = result
                with st.expander("👁️ Preview", expanded=False):
                    df_preview = pd.DataFrame(records)
                    n_div = sum(1 for r in records if r["status"] != "ok")
                    st.caption(f"{len(records)} produtos encontrados")
                    if n_div:
                        st.warning(f"⚠️ {n_div} divergência(s)")
                    if zerados:
                        st.info(f"🗑️ {len(zerados)} produto(s) com estoque zerado serão removidos do mestre")
                    st.dataframe(
                        df_preview[["codigo", "produto", "categoria", "qtd_sistema", "qtd_fisica", "diferenca", "nota", "status"]],
                        hide_index=True, use_container_width=True, height=250,
                    )

                # ── Produtos do estoque que não vieram na planilha ────────────
                # O relatório do BI filtra "QUANTIDADE EM ESTOQUE > 0": quem
                # zerou some da lista em vez de vir com 0. Como uma planilha
                # genuinamente parcial (uma categoria só, por ex.) é
                # indistinguível de um retrato completo, a remoção é sempre uma
                # confirmação explícita — nunca automática.
                _ausentes = st.session_state.get("_parsed_ausentes", [])
                _zerar_ausentes = False
                if is_parcial_estoque and _ausentes:
                    st.warning(
                        f"🔄 **{len(_ausentes)} produto(s) estão no estoque mas não aparecem nesta "
                        "planilha.** Se esta planilha é o retrato completo do estoque, eles zeraram "
                        "(venda, transferência ou baixa). Confirme abaixo para dar baixa neles."
                    )
                    with st.expander(f"👁️ Ver os {len(_ausentes)} produtos ausentes", expanded=False):
                        st.dataframe(
                            pd.DataFrame(_ausentes)[["codigo", "produto", "categoria", "qtd_sistema"]],
                            hide_index=True, use_container_width=True, height=250,
                        )
                    _zerar_ausentes = st.checkbox(
                        f"Dar baixa nos {len(_ausentes)} produtos ausentes "
                        "(registra a saída, gera o alerta de possível transferência, "
                        "entram na 📋 Contagem e saem do estoque)",
                        key="chk_zerar_ausentes",
                        help="Marque só se esta planilha cobre o estoque inteiro. "
                             "Se ela é um recorte (uma categoria, um local), deixe "
                             "desmarcado — senão tudo que ficou de fora sai do estoque.",
                    )

                if st.button("🚀 Processar", type="primary"):
                    with st.spinner("Processando..."):
                        # do_sync=False: o sync com o Turso acontece UMA vez só,
                        # após todas as escritas pós-upload (vendas + mapa)
                        if is_mestre_upload:
                            ok_up, msg = upload_mestre(records, do_sync=False)
                        elif is_parcial_estoque:
                            ok_up, msg = upload_parcial_estoque(
                                records, do_sync=False, zerar_ausentes=_zerar_ausentes
                            )
                        else:
                            ok_up, msg = upload_parcial(
                                records, zerados, do_sync=False,
                                data_ref=data_planilha.isoformat(),
                            )

                    if ok_up:
                        _post_errors = []
                        if not is_parcial_estoque:
                            try:
                                save_vendas_historico(
                                    records, _GRUPO_MAP, zerados,
                                    is_mestre=is_mestre_upload,
                                    data_ref=data_planilha.isoformat(),
                                    do_sync=False,
                                )
                            except Exception as _e:
                                _post_errors.append(f"Histórico de vendas não salvo: {_e}")
                        try:
                            _sync_res = sync_quantidades_from_estoque(get_db())
                            _sync_atualizadas = _sync_res["atualizadas"]
                        except Exception as _e:
                            _post_errors.append(f"Sincronização do mapa não concluída: {_e}")
                            _sync_atualizadas = 0
                        sync_db()
                        _flash_parts = [msg]
                        if _sync_atualizadas > 0:
                            _flash_parts.append(f"🗺️ Mapa do rack atualizado automaticamente ({_sync_atualizadas} posição(ões)).")
                        if _using_cloud:
                            _flash_parts.append("☁️ Sincronizado.")
                        if _post_errors:
                            _flash_parts.append("⚠️ " + " | ".join(_post_errors))
                        st.session_state["_upload_success_msg"] = " ".join(_flash_parts)
                        st.session_state.pop("alertas_cache", None)
                        st.session_state.processed_file = None
                        # A confirmação vale só para a planilha que acabou de
                        # subir: a próxima começa desmarcada.
                        st.session_state.pop("chk_zerar_ausentes", None)
                        st.session_state.pop("_parsed_ausentes", None)
                        get_current_stock.clear()
                        get_stock_count.clear()
                        get_reposicao_pendente.clear()
                        get_historico_uploads.clear()
                        get_divergencias.clear()
                        get_historico_divergencias.clear()
                        checar_reconciliacao_gv.clear()
                        st.rerun()
                    else:
                        st.error(msg)
            else:
                st.error(result)

        # Admin
        if has_mestre:
            st.markdown("---")

            # Upload de Princípios Ativos
            st.markdown("##### 🧬 Base de Princípios Ativos")
            pa_count = get_pa_count()
            if pa_count > 0:
                st.caption(f"✅ {pa_count} registros de princípios ativos carregados. A busca por princípio ativo está ativa.")
            else:
                st.caption("Carregue a planilha de princípios ativos para habilitar a busca por P.A. e a aba 🧬 P. Ativos.")

            uploaded_pa = st.file_uploader(
                "Planilha de Princípios Ativos (produtos_CAMDA.xlsx ou formato simples)",
                type=["xlsx", "xls"],
                label_visibility="collapsed", key="upload_pa"
            )
            if uploaded_pa:
                pa_records = load_principios_ativos_from_excel(uploaded_pa)
                if pa_records:
                    if st.button("🧬 Carregar Princípios Ativos", type="primary"):
                        sync_principios_ativos(pa_records)
                        st.success(f"✅ {len(pa_records)} registros de princípios ativos carregados!")
                        st.rerun()
                else:
                    st.error("Não foi possível ler a planilha. Esperado: colunas 'Produto' e 'Princípio Ativo' (ou arquivo produtos_CAMDA.xlsx com 3 abas).")

            # ── Ajuste Manual de Quantidade ───────────────────────────────
            st.markdown("---")
            st.markdown("##### ✏️ Ajuste Manual de Quantidade")
            st.caption("Pesquise o código, informe a quantidade real e salve. As vendas continuam descontando normalmente.")

            cod_ajuste = st.text_input(
                "Código do produto", placeholder="Ex: US227579", key="input_ajuste_codigo"
            ).strip()

            if cod_ajuste:
                row_aj = get_db().execute(
                    "SELECT produto, qtd_sistema, qtd_fisica FROM estoque_mestre WHERE codigo = ?",
                    (cod_ajuste,),
                ).fetchone()
                if row_aj:
                    st.info(f"**{row_aj[0]}** · código `{cod_ajuste}` · quantidade atual: **{row_aj[1]} un.**")
                    nova_qtd = st.number_input(
                        "Nova quantidade", min_value=0, value=int(row_aj[1]), step=1, key="input_nova_qtd"
                    )
                    if st.button("💾 Salvar quantidade", type="primary", key="btn_salvar_qtd"):
                        ok, msg = ajustar_qtd_manual(cod_ajuste, int(nova_qtd))
                        if ok:
                            st.success(msg)
                        else:
                            st.error(msg)
                        st.rerun()
                else:
                    st.warning(f"Código `{cod_ajuste}` não encontrado no mestre.")

            # ── Excluir registro do mestre ────────────────────────────────
            st.markdown("---")
            st.markdown("##### 🗑️ Excluir Registro do Mestre")
            st.caption(
                "Use quando um código foi importado errado e precisa ser removido. "
                "Não afeta vendas, lançamentos nem nenhuma outra tabela."
            )

            cod_excluir = st.text_input(
                "Código a excluir", placeholder="Ex: 227579", key="input_excluir_codigo"
            ).strip()

            if cod_excluir:
                row_exc = get_db().execute(
                    "SELECT produto, qtd_sistema FROM estoque_mestre WHERE codigo = ?",
                    (cod_excluir,),
                ).fetchone()
                if row_exc:
                    st.warning(
                        f"Encontrado: **{row_exc[0]}** · código `{cod_excluir}` · {row_exc[1]} un.  \n"
                        "Essa ação remove apenas este registro do mestre. Nenhum dado de venda ou lançamento é alterado."
                    )
                    if "confirm_excluir" not in st.session_state:
                        st.session_state.confirm_excluir = False

                    if not st.session_state.confirm_excluir:
                        if st.button("🗑️ Excluir este registro", type="primary", key="btn_excluir"):
                            st.session_state.confirm_excluir = True
                            st.rerun()
                    else:
                        c1, c2 = st.columns(2)
                        with c1:
                            if st.button("Sim, excluir", type="primary", key="btn_confirm_excluir"):
                                ok, msg = excluir_produto_mestre(cod_excluir)
                                st.session_state.confirm_excluir = False
                                if ok:
                                    st.success(msg)
                                else:
                                    st.error(msg)
                                st.rerun()
                        with c2:
                            if st.button("Cancelar", key="btn_cancel_excluir"):
                                st.session_state.confirm_excluir = False
                                st.rerun()
                else:
                    st.info(f"Código `{cod_excluir}` não encontrado no mestre.")

            st.markdown("---")
            _, col_sync, col_reset = st.columns([2, 1, 1])
            with col_sync:
                if _using_cloud and st.button("🔄 Sincronizar"):
                    sync_db()
                    st.rerun()
            with col_reset:
                if st.session_state.confirm_reset:
                    st.warning("Tem certeza?")
                    c1, c2 = st.columns(2)
                    with c1:
                        if st.button("Sim, limpar"):
                            reset_db()
                            st.session_state.confirm_reset = False
                            st.rerun()
                    with c2:
                        if st.button("Cancelar"):
                            st.session_state.confirm_reset = False
                            st.rerun()
                else:
                    if st.button("🗑️ Limpar BD"):
                        st.session_state.confirm_reset = True
                        st.rerun()

        # ── Gerenciar Fabricantes ─────────────────────────────────────────────
        if has_mestre:
            st.markdown("---")
            _df_fab_up = get_fabricantes_produtos()
            with st.expander("🏭 Gerenciar Fabricantes", expanded=False):
                st.caption("Associe cada fabricante aos seus produtos. Os produtos vêm do estoque atual.")
                _ufab_c1, _ufab_c2, _ufab_c3 = st.columns([2, 3, 1])
                with _ufab_c1:
                    _ufab_nome = st.text_input(
                        "Fabricante",
                        placeholder="Ex.: FMC, Bayer…",
                        key="up_fab_new_name",
                        label_visibility="collapsed",
                    )
                with _ufab_c2:
                    _ufab_prods = sorted(df_mestre["produto"].dropna().unique().tolist())
                    _ufab_prod = st.selectbox(
                        "Produto",
                        options=_ufab_prods,
                        key="up_fab_new_prod",
                        label_visibility="collapsed",
                    )
                with _ufab_c3:
                    if st.button("➕ Adicionar", key="up_fab_add_btn", use_container_width=True):
                        if _ufab_nome and _ufab_nome.strip() and _ufab_prod:
                            if upsert_fabricante_produto(_ufab_nome.strip(), _ufab_prod):
                                st.success(f"✅ {_ufab_nome.strip()} ← {_ufab_prod}")
                                st.rerun()
                            else:
                                st.error("Erro ao salvar.")
                        else:
                            st.warning("Preencha o nome do fabricante e selecione um produto.")

                _df_fab_up_fresh = get_fabricantes_produtos()
                if not _df_fab_up_fresh.empty:
                    st.markdown("**Associações cadastradas:**")
                    for _gfab_up in sorted(_df_fab_up_fresh["fabricante"].unique().tolist()):
                        _prods_gfab_up = _df_fab_up_fresh[_df_fab_up_fresh["fabricante"] == _gfab_up]["produto"].tolist()
                        _gcols_up = st.columns([3, 1])
                        with _gcols_up[0]:
                            st.markdown(
                                f'<div style="margin:4px 0;font-size:13px">'
                                f'<span style="color:var(--c-text);font-weight:600">{_gfab_up}</span>'
                                f'<span style="color:var(--c-muted);font-size:11px;margin-left:8px">'
                                f'{", ".join(_prods_gfab_up)}</span></div>',
                                unsafe_allow_html=True,
                            )
                        with _gcols_up[1]:
                            if st.button(f"🗑️ Remover {_gfab_up}", key=f"up_fab_del_{_gfab_up}", use_container_width=True):
                                if delete_fabricante(_gfab_up):
                                    st.rerun()

            # ── Mapear / corrigir P.A. ────────────────────────────────────────
            _mapa_db_up = {
                str(r["produto"]).strip().upper(): str(r["principio_ativo"]).strip()
                for _, r in get_principios_ativos().iterrows()
            }
            _render_pa_mapper(df_mestre, {**carregar_mapa_produtos_camda(), **_mapa_db_up}, "up_pa_map")

# ── Rodapé ──────────────────────────────────────────────────────────────────
st.markdown("---")
if _using_cloud:
    st.markdown('<div class="sync-badge">☁️ CONECTADO AO TURSO · BANCO COMPARTILHADO</div>', unsafe_allow_html=True)
else:
    st.markdown('<div class="sync-badge">⚠️ MODO LOCAL · Configure TURSO_DATABASE_URL e TURSO_AUTH_TOKEN para compartilhar</div>', unsafe_allow_html=True)

# ── Tela sem dados ───────────────────────────────────────────────────────────
if not has_mestre:
    if _using_cloud:
        col_sync, _ = st.columns([1, 3])
        with col_sync:
            if st.button("🔄 Sincronizar com Turso", key="sync_empty_state"):
                try:
                    _get_connection().sync()
                    st.session_state.pop("_synced", None)
                    st.rerun()
                except Exception as _e_sync:
                    st.error(f"Erro ao sincronizar: {_e_sync}")
    st.markdown(
        '<div style="text-align:center;color:var(--c-muted);padding:60px 20px;font-size:1rem;">'
        "Faça o upload da planilha mestre abaixo para começar 👇</div>",
        unsafe_allow_html=True,
    )
