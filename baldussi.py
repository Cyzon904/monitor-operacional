"""Integração com a API da Baldussi (telefonia) para o Monitor Operacional.

Segredos necessários (.streamlit/secrets.toml ou Secrets do Streamlit Cloud):
    BALDUSSI_USUARIO = "..."
    BALDUSSI_TOKEN   = "..."
    BALDUSSI_BASE_URL = "https://cloud3.baldussi.com.br/suite/api"   # opcional
"""
import re
from datetime import datetime, timezone, timedelta

import requests
import streamlit as st

FUSO_BR = timezone(timedelta(hours=-3))
BASE_URL_PADRAO = "https://cloud3.baldussi.com.br/suite/api"
TIMEOUT = 15

# GET /listar_historico_chamada: pede o período (data/hora inicial e final, obrigatórios),
# até 1000 chamadas por vez (quantidade) e pagina com pos_registro_inicial.
POR_PAGINA = 1000
MAX_PAGINAS = 10   # trava de segurança (10.000 chamadas)

RE_RAMAL = re.compile(r"^[a-z0-9_]+-\d+$", re.I)
RE_RAMAL_NO_TEXTO = re.compile(r"RAMAL:\s*([A-Za-z0-9_]+-\d+)")


# ---------------------------------------------------------------------------
# Funções puras (sem Streamlit): fáceis de testar
# ---------------------------------------------------------------------------

def ts_da_data(texto):
    """'15/12/2026 16:19:34' (horário de Brasília) -> timestamp. None se não der."""
    try:
        dt = datetime.strptime(str(texto).strip(), "%d/%m/%Y %H:%M:%S")
        return dt.replace(tzinfo=FUSO_BR).timestamp()
    except (ValueError, TypeError):
        return None


def numero_externo(origem):
    """'41987753674 (DID: 4139060320)' -> '41987753674'."""
    return re.sub(r"\s*\(DID:.*\)", "", str(origem or "")).strip()


def atendida_entrada(chamada):
    """Ligação recebida de um número externo e atendida por algum ramal.

    Exclui: chamadas de saída (origem é ramal), abandono na URA/fila (sem ramal no
    percurso) e chamadas que não completaram (sip_code diferente de 200).
    """
    origem = str(chamada.get("origem", "")).strip()
    if not origem or origem == "-" or RE_RAMAL.match(origem):
        return False
    if str(chamada.get("sip_code", "")) != "200":
        return False
    etapas = [e.strip() for e in str(chamada.get("recursos", "")).split("->")]
    return "RAMAL" in etapas


def estatisticas_historico(chamadas, ramal_para_intercom, ts_inicio):
    """Conta ligações recebidas e atendidas por agente da equipe.

    Retorna (stats_por_agente, total_atendidas, detalhes_por_agente), no mesmo formato
    que o painel usava com o Aircall. Numa transferência, todos os ramais da equipe
    que aparecem no percurso da ligação contam (como o Aircall fazia).
    """
    stats, detalhes, vistos, total = {}, {}, set(), 0
    for c in chamadas:
        cid = str(c.get("chamada_id", ""))
        if cid in vistos:
            continue
        ts = ts_da_data(c.get("data"))
        if ts is None or ts < ts_inicio:
            continue
        if not atendida_entrada(c):
            continue

        ids = []
        for ramal in RE_RAMAL_NO_TEXTO.findall(str(c.get("recursos_detalhado", ""))):
            iid = ramal_para_intercom.get(ramal.lower())
            if iid and iid not in ids:
                ids.append(iid)
        if not ids:
            continue

        vistos.add(cid)
        total += 1
        links = c.get("link_gravacao") or []
        item = {
            "id": cid,
            "started_at": ts,
            "link": links[0] if links else "",
            "number": numero_externo(c.get("origem")) or "Desconhecido",
            "tipo": "entrada",
        }
        for iid in ids:
            stats[iid] = stats.get(iid, 0) + 1
            detalhes.setdefault(iid, []).append(dict(item))
    return stats, total, detalhes


def estatisticas_saida(chamadas, ramal_para_intercom, ts_inicio):
    """Ligações que o agente discou (origem = ramal da equipe).

    Conta como discada: chamada para número externo, ou chamada externa que o agente
    transferiu (TRANSF no percurso). Ramal para ramal sem transferência (interna) fica de fora.
    Retorna (atendidas_por_agente, tentativas_por_agente, total_atendidas, detalhes_por_agente),
    "atendida" = sip_code 200.
    """
    atendidas, tentativas, detalhes, vistos, total = {}, {}, {}, set(), 0
    for c in chamadas:
        cid = str(c.get("chamada_id", ""))
        if cid in vistos:
            continue
        ts = ts_da_data(c.get("data"))
        if ts is None or ts < ts_inicio:
            continue
        iid = ramal_para_intercom.get(str(c.get("origem", "")).strip().lower())
        if not iid:
            continue
        destino = str(c.get("destino", "")).strip()
        etapas = [e.strip() for e in str(c.get("recursos", "")).split("->")]
        externo = destino not in ("", "-") and not RE_RAMAL.match(destino)
        if not (externo or "TRANSF" in etapas):
            continue

        vistos.add(cid)
        tentativas[iid] = tentativas.get(iid, 0) + 1
        if str(c.get("sip_code", "")) != "200":
            continue
        atendidas[iid] = atendidas.get(iid, 0) + 1
        total += 1
        links = c.get("link_gravacao") or []
        detalhes.setdefault(iid, []).append({
            "id": cid, "started_at": ts, "tipo": "saida",
            "link": links[0] if links else "",
            "number": destino if externo else f"transferida ({destino})",
        })
    return atendidas, tentativas, total, detalhes


def em_ligacao_agora(chamadas_online, ramal_para_intercom):
    """Quem está falando agora, segundo /listar_chamadas_online.

    Retorna {intercom_id: {"segundos": int, "numero": str}}. Observação: numa
    transferência a API segue listando a ligação só no ramal que a iniciou.
    """
    saida = {}
    for c in chamadas_online:
        if str(c.get("status", "")).lower() != "falando":
            continue
        origem, destino = str(c.get("origem", "")), str(c.get("destino", ""))
        try:
            segundos = int(float(str(c.get("duracao", "0")).replace(",", ".")))
        except ValueError:
            segundos = 0
        for lado, outro in ((origem, destino), (destino, origem)):
            iid = ramal_para_intercom.get(lado.strip().lower())
            if iid:
                saida[iid] = {"segundos": segundos, "numero": numero_externo(outro)}
    return saida


# ---------------------------------------------------------------------------
# Chamadas à API
# ---------------------------------------------------------------------------

def _get(caminho, params=None):
    if "BALDUSSI_USUARIO" not in st.secrets or "BALDUSSI_TOKEN" not in st.secrets:
        return None
    base = str(st.secrets.get("BALDUSSI_BASE_URL", BASE_URL_PADRAO)).rstrip("/")
    headers = {
        "usuario": st.secrets["BALDUSSI_USUARIO"],
        "token": st.secrets["BALDUSSI_TOKEN"],
        "Accept": "application/json",
    }
    try:
        resp = requests.get(f"{base}{caminho}", headers=headers, params=params, timeout=TIMEOUT)
        if resp.status_code != 200:
            print(f"Erro Baldussi {caminho}: HTTP {resp.status_code}")
            return None
        dados = resp.json()
    except Exception as e:
        print(f"Erro de conexão com a Baldussi ({caminho}): {e}")
        return None
    if isinstance(dados, list):
        dados = dados[0] if dados else {}
    return dados


@st.cache_data(ttl=60, show_spinner=False)
def buscar_historico(ts_inicio):
    """Chamadas do período [ts_inicio, agora]. Retorna (chamadas, completo).

    Pagina até trazer tudo; completo=False se a API falhar no meio ou passar da trava.
    """
    ini = datetime.fromtimestamp(ts_inicio, FUSO_BR)
    fim = datetime.now(FUSO_BR)
    params = {
        "data_inicial": ini.strftime("%d/%m/%Y"), "hora_inicial": ini.strftime("%H:%M"),
        "data_final": fim.strftime("%d/%m/%Y"), "hora_final": fim.strftime("%H:%M"),
        "quantidade": POR_PAGINA,
    }
    chamadas, pos = [], 0
    for _ in range(MAX_PAGINAS):
        resp = _get("/listar_historico_chamada", {**params, "pos_registro_inicial": pos})
        if resp is None:
            return chamadas, False
        lote = resp.get("dados") or []
        chamadas.extend(lote)
        pos += len(lote)
        total = int(resp.get("qtd_total_resultados", pos) or 0)
        if not lote or pos >= total:
            return chamadas, True
    return chamadas, False


@st.cache_data(ttl=30, show_spinner=False)
def buscar_chamadas_online():
    resp = _get("/listar_chamadas_online")
    if not resp:
        return []
    return resp.get("dados") or []
