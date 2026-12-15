"""Lista de agentes (e-mail, ID do Intercom e ramal da Baldussi) lida de uma planilha.

Fonte, em ordem:
  1. Secret AGENTES_PLANILHA_URL: link CSV de uma planilha do Google
     (Arquivo > Compartilhar > Publicar na Web > aba > formato CSV).
  2. Arquivo agentes.xlsx (ou agentes.csv) ao lado deste arquivo, no repositório.

Colunas: Email | Intercom_ID | Ramal | Ativo   (Ativo: "sim"/"não"; vazio conta como sim)
"""
import os
import pandas as pd
import streamlit as st

PASTA = os.path.dirname(os.path.abspath(__file__))
COLUNAS = ["email", "intercom_id", "ramal", "ativo"]


def _normalizar_colunas(df):
    df = df.rename(columns=lambda c: str(c).strip().lower().replace(" ", "_"))
    for c in COLUNAS:
        if c not in df.columns:
            df[c] = ""
    return df[COLUNAS].fillna("").astype(str).apply(lambda col: col.str.strip())


def _ler_planilha():
    url = st.secrets.get("AGENTES_PLANILHA_URL", "") if hasattr(st, "secrets") else ""
    if url:
        return pd.read_csv(url, dtype=str)
    for nome in ("agentes.xlsx", "agentes.csv"):
        caminho = os.path.join(PASTA, nome)
        if os.path.exists(caminho):
            return pd.read_excel(caminho, dtype=str) if nome.endswith("xlsx") else pd.read_csv(caminho, dtype=str)
    raise FileNotFoundError("Planilha de agentes não encontrada (agentes.xlsx ou AGENTES_PLANILHA_URL).")


@st.cache_data(ttl=300, show_spinner=False)
def carregar_agentes():
    """Retorna (AGENTS_MAP {email: intercom_id}, RAMAL_PARA_INTERCOM {ramal minúsculo: intercom_id})."""
    df = _normalizar_colunas(_ler_planilha())
    df = df[(df["email"] != "") & (df["intercom_id"] != "")]
    df = df[~df["ativo"].str.lower().isin(["não", "nao", "n", "false", "0"])]
    df["email"] = df["email"].str.lower()
    agentes = dict(zip(df["email"], df["intercom_id"]))
    ramais = {r.lower(): i for r, i in zip(df["ramal"], df["intercom_id"]) if r}
    return agentes, ramais
