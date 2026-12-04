"""Histórico de lotes — guarda o que a planilha de validade apaga a cada upload.

Duas tabelas, separadas de propósito:
- `lotes_historico`: o que o SISTEMA disse (planilha SIG de validade), uma linha
  por filial + produto + lote. Lote que some da planilha continua aqui.
- `lotes_conferidos`: o que foi VISTO no galpão (conferência física).

`validade_lotes` não é alterada: este módulo só lê de lá.
"""
import csv
import io
import re
import unicodedata
from datetime import datetime, timedelta, timezone

import streamlit as st

_BRT = timezone(timedelta(hours=-3))
_LIMITE = 100

_SQL_SINCRONIZAR = """
    INSERT INTO lotes_historico
        (filial, produto, lote, grupo, fabricacao, vencimento, quantidade,
         primeira_vez, ultima_vez)
    SELECT COALESCE(filial, ''), produto, lote, MAX(grupo), MAX(fabricacao),
           MAX(vencimento), SUM(quantidade), MAX(uploaded_em), MAX(uploaded_em)
    FROM validade_lotes
    WHERE true
    GROUP BY COALESCE(filial, ''), produto, lote
    ON CONFLICT(filial, produto, lote) DO UPDATE SET
        grupo = excluded.grupo,
        fabricacao = excluded.fabricacao,
        vencimento = excluded.vencimento,
        quantidade = excluded.quantidade,
        ultima_vez = excluded.ultima_vez
    WHERE excluded.ultima_vez > lotes_historico.ultima_vez
"""


def criar_tabelas(conn) -> None:
    """DDL idempotente + carga inicial com a planilha que está no banco hoje."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS lotes_historico (
            filial TEXT NOT NULL DEFAULT '',
            produto TEXT NOT NULL,
            lote TEXT NOT NULL,
            grupo TEXT DEFAULT '',
            fabricacao TEXT DEFAULT '',
            vencimento TEXT DEFAULT '',
            quantidade INTEGER DEFAULT 0,
            primeira_vez TEXT NOT NULL,
            ultima_vez TEXT NOT NULL,
            PRIMARY KEY (filial, produto, lote)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS lotes_conferidos (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            produto TEXT NOT NULL,
            lote TEXT NOT NULL,
            fabricacao TEXT DEFAULT '',
            vencimento TEXT DEFAULT '',
            quantidade INTEGER DEFAULT 0,
            obs TEXT DEFAULT '',
            conferido_em TEXT NOT NULL
        )
    """)
    conn.execute(_SQL_SINCRONIZAR)


def sincronizar(conn) -> None:
    """Chamar DEPOIS do commit de um upload de validade. Faz o próprio commit."""
    try:
        conn.execute(_SQL_SINCRONIZAR)
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise


def _norm(s) -> str:
    s = unicodedata.normalize("NFD", str(s or ""))
    return "".join(c for c in s if unicodedata.category(c) != "Mn").upper()


def _casa(termos, *campos) -> bool:
    alvo = _norm(" ".join(str(c or "") for c in campos))
    return all(t in alvo for t in termos)


def buscar(conn, texto: str):
    """(sistema, conferidos) cujo produto/código/lote contém todos os termos."""
    termos = _norm(texto).split()
    if not termos:
        return [], []
    ultimo = conn.execute("SELECT MAX(uploaded_em) FROM validade_lotes").fetchone()
    ultimo = (ultimo[0] if ultimo else "") or ""
    sistema = [
        {"filial": r[0], "produto": r[1], "lote": r[2], "fabricacao": r[3],
         "vencimento": r[4], "quantidade": r[5], "primeira_vez": r[6],
         "ultima_vez": r[7], "na_planilha": bool(ultimo) and r[7] >= ultimo}
        for r in conn.execute(
            "SELECT filial, produto, lote, fabricacao, vencimento, quantidade, "
            "primeira_vez, ultima_vez FROM lotes_historico "
            "ORDER BY produto, ultima_vez DESC, lote").fetchall()
        if _casa(termos, r[1], r[2])
    ]
    conferidos = [
        {"id": r[0], "produto": r[1], "lote": r[2], "fabricacao": r[3],
         "vencimento": r[4], "quantidade": r[5], "obs": r[6], "conferido_em": r[7]}
        for r in conn.execute(
            "SELECT id, produto, lote, fabricacao, vencimento, quantidade, obs, "
            "conferido_em FROM lotes_conferidos "
            "ORDER BY produto, conferido_em DESC, lote").fetchall()
        if _casa(termos, r[1], r[2])
    ]
    return sistema, conferidos


def _data(v) -> str:
    """'2029-05-31 ...' → '31/05/2029'; outro texto volta como está."""
    v = str(v or "").strip()
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})", v)
    return f"{m[3]}/{m[2]}/{m[1]}" if m else (v or "não informada")


def resumo_texto(sistema, conferidos) -> str:
    """Texto pronto para copiar e mandar à matriz."""
    produtos = sorted({x["produto"] for x in sistema + conferidos})
    blocos = []
    for p in produtos:
        linhas = [p]
        fis = [c for c in conferidos if c["produto"] == p]
        if fis:
            linhas.append("Conferido no galpão:")
            linhas += [
                f"- Lote {c['lote']} | {c['quantidade']} un. | Fab. {_data(c['fabricacao'])}"
                f" | Val. {_data(c['vencimento'])} | em {_data(c['conferido_em'])}"
                + (f" | {c['obs']}" if c["obs"] else "")
                for c in fis
            ]
        sis = [s for s in sistema if s["produto"] == p]
        if sis:
            linhas.append("Sistema (planilha de validade):")
            linhas += [
                f"- Lote {s['lote']} | {s['quantidade']} un. | Fab. {_data(s['fabricacao'])}"
                f" | Val. {_data(s['vencimento'])} | "
                + ("na planilha atual" if s["na_planilha"]
                   else f"saiu (visto até {_data(s['ultima_vez'])})")
                for s in sis
            ]
        blocos.append("\n".join(linhas))
    return "\n\n".join(blocos)


def _csv(sistema, conferidos) -> bytes:
    out = io.StringIO()
    w = csv.writer(out, delimiter=";")
    w.writerow(["origem", "produto", "lote", "fabricacao", "validade",
                "quantidade", "data", "situacao_ou_obs"])

    def seguro(v):  # texto livre não vira fórmula no Excel
        v = str(v or "")
        return "'" + v if v[:1] in ("=", "+", "-", "@") else v

    for c in conferidos:
        w.writerow(["conferido", seguro(c["produto"]), seguro(c["lote"]),
                    seguro(c["fabricacao"]), seguro(c["vencimento"]),
                    c["quantidade"], c["conferido_em"], seguro(c["obs"])])
    for s in sistema:
        w.writerow(["sistema", seguro(s["produto"]), seguro(s["lote"]),
                    s["fabricacao"], s["vencimento"], s["quantidade"],
                    s["ultima_vez"], "atual" if s["na_planilha"] else "saiu"])
    return out.getvalue().encode("utf-8-sig")


def registrar_conferencia(conn, produto, lote, fabricacao, vencimento, quantidade, obs):
    try:
        conn.execute(
            "INSERT INTO lotes_conferidos (produto, lote, fabricacao, vencimento, "
            "quantidade, obs, conferido_em) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (produto.strip(), lote.strip(), fabricacao.strip(), vencimento.strip(),
             int(quantidade), obs.strip(),
             datetime.now(tz=_BRT).strftime("%Y-%m-%d %H:%M:%S")))
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise


def apagar_conferencia(conn, id_: int):
    try:
        conn.execute("DELETE FROM lotes_conferidos WHERE id = ?", (id_,))
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise


def render_historico_lotes(get_db, sync_db) -> None:
    """Expander dentro da aba 📅 Validade."""
    with st.expander("🗂️ Histórico de lotes", expanded=False):
        flash = st.session_state.pop("lh_flash", None)
        if flash:
            st.success(flash)
        texto = st.text_input("Buscar por produto, código ou lote", key="lh_busca")
        if not texto.strip():
            st.caption("Digite para ver os lotes guardados e registrar conferência.")
            return
        try:
            sistema, conferidos = buscar(get_db(), texto)
        except Exception as e:
            st.error(f"❌ Erro ao ler o histórico: {e}")
            return

        produtos = sorted({x["produto"] for x in sistema + conferidos})
        if not produtos:
            st.info("Nada encontrado no histórico.")
            return

        if len(sistema) + len(conferidos) > _LIMITE:
            st.warning(f"Muitos resultados ({len(sistema) + len(conferidos)}). Refine a busca.")
        else:
            st.code(resumo_texto(sistema, conferidos), language=None, wrap_lines=True)
        st.download_button("⬇️ Baixar CSV", _csv(sistema, conferidos),
                           "historico_lotes.csv", "text/csv", key="lh_csv")

        with st.form("lh_form", clear_on_submit=True):
            st.markdown("**Registrar lote visto no galpão**")
            produto = st.selectbox("Produto", produtos, key="lh_prod")
            lote = st.text_input("Lote")
            c1, c2, c3 = st.columns(3)
            fab = c1.text_input("Fabricação", placeholder="05/2025")
            val = c2.text_input("Validade", placeholder="05/2029")
            qtd = c3.number_input("Quantidade", min_value=0, step=1)
            obs = st.text_input("Observação (opcional)")
            if st.form_submit_button("💾 Salvar conferência"):
                if not lote.strip() or qtd <= 0:
                    st.error("Informe o lote e a quantidade.")
                else:
                    try:
                        registrar_conferencia(get_db(), produto, lote, fab, val, qtd, obs)
                        sync_db()
                        st.session_state["lh_flash"] = f"Lote {lote.strip()} registrado."
                        st.rerun()
                    except Exception as e:
                        st.error(f"❌ Erro ao salvar: {e}")

        if conferidos and len(conferidos) <= _LIMITE:
            rotulos = {c["id"]: f"{c['lote']} · {c['quantidade']} un. · "
                                f"{_data(c['conferido_em'])} · {c['produto']}"
                       for c in conferidos}
            alvo = st.selectbox("Apagar conferência lançada errada", list(rotulos),
                                format_func=rotulos.get, index=None, key="lh_del")
            if alvo is not None and st.button("🗑️ Apagar", key="lh_del_btn"):
                try:
                    apagar_conferencia(get_db(), alvo)
                    sync_db()
                    st.session_state["lh_flash"] = "Conferência apagada."
                    st.rerun()
                except Exception as e:
                    st.error(f"❌ Erro ao apagar: {e}")
