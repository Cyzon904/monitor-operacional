import streamlit as st 
import pandas as pd 
import time 
import re 
import requests 
from datetime import datetime, timezone, timedelta 
import os 
import json 

from utils import check_password, make_api_request, send_slack_alert 
from agentes import carregar_agentes
from baldussi import (
    buscar_historico, buscar_chamadas_online,
    estatisticas_historico, estatisticas_saida, em_ligacao_agora,
)

st.set_page_config(page_title="Monitor Operacional", page_icon="🚀", layout="wide")

if not check_password():
    st.stop()

try:
    APP_ID = st.secrets["INTERCOM_APP_ID"]
except KeyError:
    st.error("❌ Erro Crítico: 'INTERCOM_APP_ID' não encontrado no secrets.toml")
    st.stop()

TEAMS_IDS = ["2975006", "1972225", "11498964"]

NOMES_TIMES = {
    "2975006": "Customer Success - Atendimento - Distribuição das conversas",
    "1972225": "Customer Success",
    "11498964": "Atendimento inicial"
}

META_AGENTES = 4
FUSO_BR = timezone(timedelta(hours=-3)) 

# Agentes e ramais vêm da planilha agentes.xlsx (ou do link em AGENTES_PLANILHA_URL)
AGENTS_MAP, RAMAL_PARA_INTERCOM = carregar_agentes()


def fmt_duracao(segundos):
    m, s = divmod(int(segundos), 60)
    return f"{m}:{s:02d}"

@st.cache_data(ttl=60, show_spinner=False)
def get_admin_details(): 
    url = "https://api.intercom.io/admins" 
    data = make_api_request("GET", url)
    dados = {}
    if data:
        for admin in data.get('admins', []):
            dados[admin['id']] = {
                'name': admin['name'],
                'is_away': admin.get('away_mode_enabled', False)
            }
    return dados

@st.cache_data(ttl=60, show_spinner=False)
def get_team_members(team_id):
    url = f"https://api.intercom.io/teams/{team_id}"
    data = make_api_request("GET", url)
    if data: return data.get('admin_ids', [])
    return []

@st.cache_data(ttl=60, show_spinner=False)
def count_conversations(admin_id, state):
    url = "https://api.intercom.io/conversations/search"
    payload = {
        "query": {
            "operator": "AND",
            "value": [
                {"field": "state", "operator": "=", "value": state},
                {"field": "admin_assignee_id", "operator": "=", "value": admin_id}
            ]
        }
    }
    data = make_api_request("POST", url, json=payload)
    if data: return data.get('total_count', 0)
    return 0

@st.cache_data(ttl=60, show_spinner=False)
def get_team_queue_details(team_id):
    url = "https://api.intercom.io/conversations/search"
    
    # O Intercom exige que IDs sejam strings na busca
    payload = {
        "query": {
            "operator": "AND",
            "value": [
                {"field": "state", "operator": "=", "value": "open"},
                {"field": "team_assignee_id", "operator": "=", "value": str(team_id)} 
            ]
        },
        "pagination": {"per_page": 150} # Aumentado o limite para trazer mais dados
    }
    
    detalhes_fila = []
    data = make_api_request("POST", url, json=payload)
    
    if data:
        # Pega a primeira página de tickets
        for conv in data.get('conversations', []):
            # Validação mais segura do que "is None"
            if not conv.get('admin_assignee_id'):
                detalhes_fila.append({'id': conv['id']})
                
        # Varre as próximas páginas para garantir que nenhum ticket da fila fique de fora
        pages = data.get('pages', {})
        cursor = (pages.get('next') or {}).get('starting_after')
        
        limite_paginas = 0 # Prevenção de segurança
        while cursor and limite_paginas < 5:
            payload["pagination"]["starting_after"] = cursor
            data_page = make_api_request("POST", url, json=payload)
            
            if not data_page:
                break
                
            for conv in data_page.get('conversations', []):
                if not conv.get('admin_assignee_id'):
                    detalhes_fila.append({'id': conv['id']})
                    
            pages = data_page.get('pages', {})
            cursor = (pages.get('next') or {}).get('starting_after')
            limite_paginas += 1
            
    return detalhes_fila

@st.cache_data(ttl=60, show_spinner=False)
def get_daily_stats(team_id, ts_inicio, minutos_recente=30):
    url = "https://api.intercom.io/conversations/search"
    ts_corte_recente = int(time.time()) - (minutos_recente * 60)

    payload = {
        "query": {
            "operator": "AND",
            "value": [
                {"field": "created_at", "operator": ">", "value": ts_inicio},
                {"field": "team_assignee_id", "operator": "=", "value": team_id}
            ]
        },
        "pagination": {"per_page": 150}
    }
    
    data = make_api_request("POST", url, json=payload)
    
    stats_periodo = {}
    stats_30min = {}
    detalhes_por_agente = {} 
    total_periodo = 0
    total_recente = 0
    
    if data:
        conversas = data.get('conversations', [])
        total_periodo = len(conversas)
        for conv in conversas: 
            aid = str(conv.get('admin_assignee_id')) if conv.get('admin_assignee_id') else "FILA"
            stats_periodo[aid] = stats_periodo.get(aid, 0) + 1
            
            if aid not in detalhes_por_agente: detalhes_por_agente[aid] = []
            
            detalhes_por_agente[aid].append({
                'id': conv['id'],
                'created_at': conv['created_at'],
                'link': f"https://app.intercom.com/a/inbox/{APP_ID}/inbox/conversation/{conv['id']}"
            })
            
            if conv['created_at'] > ts_corte_recente:
                stats_30min[aid] = stats_30min.get(aid, 0) + 1
                total_recente += 1
                
    return total_periodo, total_recente, stats_periodo, stats_30min, detalhes_por_agente

@st.cache_data(ttl=60, show_spinner=False) 
def get_latest_conversations(team_id, ts_inicio, limit=10):
    url = "https://api.intercom.io/conversations/search"
    payload = {
        "query": {
            "operator": "AND",
            "value": [
                {"field": "created_at", "operator": ">", "value": ts_inicio},
                {"field": "team_assignee_id", "operator": "=", "value": team_id}
            ]
        },
        "sort": { "field": "created_at", "order": "descending" },
        "pagination": {"per_page": limit}
    }
    data = make_api_request("POST", url, json=payload)
    if data: return data.get('conversations', [])
    return []

@st.cache_data(ttl=60, show_spinner=False)
def get_baldussi_stats(ts_inicio):
    """Ligações recebidas e atendidas por agente, com link de gravação (histórico da Baldussi)."""
    chamadas, completo = buscar_historico(ts_inicio)
    stats, total, detalhes = estatisticas_historico(chamadas, RAMAL_PARA_INTERCOM, ts_inicio)
    s_ok, s_tent, s_total, s_det = estatisticas_saida(chamadas, RAMAL_PARA_INTERCOM, ts_inicio)
    incompleto = not completo
    saida = {"atendidas": s_ok, "tentativas": s_tent, "total": s_total, "detalhes": s_det}
    return stats, total, detalhes, incompleto, saida

@st.cache_data(ttl=30, show_spinner=False)
def get_baldussi_status():
    """Quem está em ligação agora (Chamadas online da Baldussi), por ID do Intercom."""
    return em_ligacao_agora(buscar_chamadas_online(), RAMAL_PARA_INTERCOM)

@st.fragment(run_every=60)
def atualizar_painel():
    st.title("🚀 Monitor Operacional (Tempo Real)") 

    if "ultimo_alerta_ts" not in st.session_state: 
        st.session_state["ultimo_alerta_ts"] = 0

    col_filtro, _ = st.columns([1, 3])
    with col_filtro: 
        periodo_selecionado = st.radio(
            "📅 Período de Análise:", 
            ["Hoje (Desde 00:00)", "Últimas 48h"], 
            horizontal=True
        )

    st.markdown("---")

    now = datetime.now(FUSO_BR)
    if "Hoje" in periodo_selecionado:
        ts_inicio = int(now.replace(hour=0, minute=0, second=0).timestamp())
        texto_volume = "Volume (Dia / 30min)"
    else:
        ts_inicio = int((now - timedelta(hours=48)).timestamp())
        texto_volume = "Volume (48h / 30min)"

    admins = get_admin_details()
    
    ids_time_set = set()
    fila = []
    vol_periodo = 0
    vol_rec = 0
    stats_periodo = {}
    stats_rec = {}
    detalhes_agente = {}
    ultimas_temp = []

    for t_id in TEAMS_IDS:
        ids_time_set.update(get_team_members(t_id))
        
        fila_do_time = get_team_queue_details(t_id)
        nome_do_time = NOMES_TIMES.get(t_id, f"Time {t_id}")
        
        for ticket in fila_do_time:
            ticket['nome_time'] = nome_do_time
            ticket['team_id'] = t_id
            
        fila.extend(fila_do_time)
        
        vp, vr, sp, sr, da = get_daily_stats(t_id, ts_inicio)
        vol_periodo += vp
        vol_rec += vr
        
        for aid, val in sp.items(): stats_periodo[aid] = stats_periodo.get(aid, 0) + val
        for aid, val in sr.items(): stats_rec[aid] = stats_rec.get(aid, 0) + val
        
        for aid, lista in da.items():
            if aid not in detalhes_agente: detalhes_agente[aid] = []
            detalhes_agente[aid].extend(lista)
            
        ultimas_temp.extend(get_latest_conversations(t_id, ts_inicio, 10))

    ids_time = list(ids_time_set)
    ultimas = sorted(ultimas_temp, key=lambda x: x['created_at'], reverse=True)[:10]

    stats_ligacoes, total_atendidas, detalhes_calls, historico_incompleto, saida = get_baldussi_stats(ts_inicio)
    em_ligacao = get_baldussi_status()

    online = 0
    em_ligacao_agora_qtd = 0
    tabela = []
    
    lista_sobrecarga = []
    lista_alta_demanda = []
    
    for mid in ids_time:
        sid = str(mid)
        info = admins.get(sid, {'name': f'ID {sid}', 'is_away': True})
        
        if not info['is_away']: online += 1
        emoji = "🔴" if info['is_away'] else "🟢"
        
        abertos = count_conversations(mid, 'open')
        pausados = count_conversations(mid, 'snoozed')
        volume_recente = stats_rec.get(sid, 0)
        
        ligacoes = stats_ligacoes.get(sid, 0)
        
        # --- Telefonia (Baldussi): em ligação agora ou sem ligação ---
        ativa = em_ligacao.get(sid)
        if ativa:
            em_ligacao_agora_qtd += 1
            status_tel_format = f"📞 Em ligação ({fmt_duracao(ativa['segundos'])})"
        else:
            status_tel_format = "⚪ Sem ligação"
        
        alerta = "⚠️" if abertos >= 10 else ""
        raio = "⚡" if volume_recente >= 3 else ""
        
        if abertos >= 10:
            lista_sobrecarga.append(f"{info['name']} ({abertos})")
            
        if volume_recente >= 3:
            lista_alta_demanda.append(f"{info['name']} ({volume_recente})")
            
        tabela.append({
            "Status Int.": emoji,               # Renomeado para não confundir
            "Telefone": status_tel_format, # Nova Coluna
            "Agente": info['name'],
            "Abertos": f"{abertos} {alerta}",
            "📞 Ligações": ligacoes, 
            "📤 Discadas": f"{saida['atendidas'].get(sid, 0)}/{saida['tentativas'].get(sid, 0)}",
            "Volume Período": stats_periodo.get(sid, 0),
            "Recente (30m)": f"{volume_recente} {raio}",
            "Pausados": pausados
        })

    tabela = sorted(tabela, key=lambda x: x['Agente'])
    tabela = sorted(tabela, key=lambda x: x['Status Int.'], reverse=True)

    msg_alerta = []
    
    fila_para_alerta = [ticket for ticket in fila if ticket.get('team_id') != "11498964"]
    
    if len(fila_para_alerta) > 0:
        msg_alerta.append(f"🔥 *CRÍTICO:* Existem *{len(fila_para_alerta)} clientes* aguardando na fila!")
    
    if online < META_AGENTES:
        msg_alerta.append(f"⚠️ *ATENÇÃO INTERCOM:* Equipe abaixo da meta! Apenas *{online}/{META_AGENTES}* online.")

    # Alerta de equipe abaixo da meta na telefonia: pendente. A Baldussi não envia login/pausa;
    # depende de saber quais ramais estão registrados (GET /listar_ramais).

    if lista_sobrecarga:
        nomes = ", ".join(lista_sobrecarga)
        msg_alerta.append(f"⚠️ *SOBRECARGA:* Agentes com 10+ tickets: {nomes}")

    if lista_alta_demanda:
        nomes = ", ".join(lista_alta_demanda)
        msg_alerta.append(f"⚡ *ALTA DEMANDA:* Agentes a todo vapor (3+ em 30m): {nomes}")

    ARQUIVO_CONTROLE = "ultimo_alerta.json" 
    TEMPO_RESFRIAMENTO = 600
    agora = time.time()
    
    ultimo_envio_geral = 0
    if os.path.exists(ARQUIVO_CONTROLE):
        try:
            with open(ARQUIVO_CONTROLE, "r") as f:
                dados = json.load(f)
                ultimo_envio_geral = dados.get("timestamp", 0)
        except:
            pass 

    def _gravar_controle(valor):
        try:
            with open(ARQUIVO_CONTROLE, "w") as f:
                json.dump({"timestamp": valor}, f)
        except Exception as e:
            print(f"Erro ao salvar arquivo de controle: {e}")

    if msg_alerta and (agora - ultimo_envio_geral > TEMPO_RESFRIAMENTO):
        texto_final = "*🚨 Alerta Monitor Suporte*\n" + "\n".join(msg_alerta)

        # Reserva o horário ANTES de enviar: com várias abas abertas, só a primeira envia
        _gravar_controle(agora)

        if send_slack_alert(texto_final):
            st.toast("🔔 Alerta enviado para o Slack!", icon="📨")
        else:
            # Falhou: devolve o horário anterior para tentar de novo no próximo ciclo
            _gravar_controle(ultimo_envio_geral)
            st.toast("⚠️ Não consegui enviar o alerta ao Slack (veja os logs do app).", icon="⚠️")

    # --- NOVO: Mudamos para 6 colunas para caber a nova métrica ---
    c1, c2, c3, c4, c5, c6 = st.columns(6) 
    
    c1.metric("Fila de Espera", len(fila), "Aguardando", delta_color="inverse")
    c2.metric(texto_volume, f"{vol_periodo} / {vol_rec}")
    
    c3.metric("📞 Ligações (Atendidas)", f"{total_atendidas}", f"📤 {saida['total']} discadas", delta_color="off")
    
    c4.metric("Online Intercom", online, f"Meta: {META_AGENTES}")
    
    c5.metric("Em ligação agora", em_ligacao_agora_qtd)

    c6.metric("Atualizado", datetime.now(FUSO_BR).strftime("%H:%M:%S"))

    if len(fila) > 0:
        st.error("🔥 **CRÍTICO: Clientes aguardando na fila!**")
        links_md = ""
        for item in fila:
            c_id = item['id']
            t_nome = item.get('nome_time', 'Geral')
            
            link = f"https://app.intercom.com/a/inbox/{APP_ID}/inbox/conversation/{c_id}"
            links_md += f"[**{t_nome}** #{c_id}]({link}) &nbsp;&nbsp; "
        st.markdown(links_md, unsafe_allow_html=True)

    if online < META_AGENTES:
        st.warning(f"⚠️ **Atenção Intercom:** Equipe abaixo da meta!")
        
    if historico_incompleto:
        st.info("ℹ️ O histórico da Baldussi trouxe só parte das ligações do período. Contagens podem estar menores que o real.")

    st.markdown("---")

    c_left, c_right = st.columns([2, 1])

    with c_left:
        st.subheader("Performance da Equipe")
        st.dataframe(
            pd.DataFrame(tabela), 
            use_container_width=True, 
            hide_index=True,
            column_order=[
                "Status Int.", 
                "Telefone", 
                "Agente", 
                "Abertos", 
                "📞 Ligações", 
                "Volume Período", 
                "Recente (30m)", 
                "Pausados"
            ]
        )
        
        st.markdown("---")
        st.subheader("🕵️ Detalhe dos Tickets por Agente")
        
        if len(ids_time) > 0:
            cols = st.columns(3)
            ordem_nomes = [t['Agente'] for t in tabela]
            
            ids_time_ordenados = sorted(ids_time, key=lambda mid: 
                ordem_nomes.index(admins.get(str(mid), {}).get('name', '')) 
                if admins.get(str(mid), {}).get('name', '') in ordem_nomes else 999
            )

            for i, mid in enumerate(ids_time_ordenados):
                sid = str(mid)
                nome = admins.get(sid, {}).get('name', 'Desconhecido')
                tickets = detalhes_agente.get(sid, [])
                
                qtd_calls = f"{stats_ligacoes.get(sid, 0)} rec. + {saida['atendidas'].get(sid, 0)} disc."
                calls_agente = detalhes_calls.get(sid, []) + saida["detalhes"].get(sid, [])
                
                with cols[i % 3]:
                    with st.expander(f"{nome} (T: {len(tickets)} | C: {qtd_calls})"):
                        
                        if tickets:
                            st.caption("📨 **Tickets Intercom**")
                            tickets_sorted = sorted(tickets, key=lambda x: x['created_at'], reverse=True)
                            for t in tickets_sorted:
                                hora = datetime.fromtimestamp(t['created_at'], tz=FUSO_BR).strftime('%H:%M')
                                st.markdown(f"⏰ {hora} - [Abrir Ticket]({t['link']})")
                        
                        if calls_agente:
                            if tickets: st.markdown("---") 
                            st.caption("📞 **Ligações Baldussi**")
                            
                            calls_sorted = sorted(calls_agente, key=lambda x: x['started_at'], reverse=True)
                            
                            for c in calls_sorted:
                                hora = datetime.fromtimestamp(c['started_at'], tz=FUSO_BR).strftime('%H:%M')
                                col_info, col_link = st.columns([3, 2])
                                icone = "📤" if c.get("tipo") == "saida" else "📥"
                                col_info.markdown(f"{icone} **{hora}** · {c.get('number', '')}")
                                # Link escondido num botão: ao abrir, a caixa tem o ícone de copiar
                                with col_link.popover("🔗 Link"):
                                    st.code(c['link'], language=None, wrap_lines=False)
                                    st.markdown(f"[⬇️ Baixar]({c['link']})")
                                
                        if not tickets and not calls_agente:
                            st.caption("Sem atividades no período.")
        else:
            st.info("Nenhum agente encontrado no time.")

    with c_right:
        st.subheader("Últimas Atribuições")
        hist_dados = []
        for conv in ultimas:
            dt_obj = datetime.fromtimestamp(conv['created_at'], tz=FUSO_BR)
            hora_fmt = dt_obj.strftime('%d/%m %H:%M')
            
            adm_id = conv.get('admin_assignee_id')
            nome_agente = "Sem Dono"
            if adm_id:
                nome_agente = admins.get(str(adm_id), {}).get('name', 'Desconhecido')
            
            source = conv.get('source') or {}   # o Intercom pode mandar source: null
            subject = source.get('subject') or ''
            if not subject:
                body = source.get('body') or ''
                clean_body = re.sub(r'<[^>]+>', ' ', body).strip()
                if not clean_body and ('<img' in body or '<figure' in body):
                    subject = "📷 [Imagem/Anexo]"
                elif not clean_body:
                    subject = "(Sem texto)"
                else:
                    subject = clean_body[:60] + "..." if len(clean_body) > 60 else clean_body
            
            c_id = conv['id']
            link = f"https://app.intercom.com/a/inbox/{APP_ID}/inbox/conversation/{c_id}"
            
            hist_dados.append({
                "Data/Hora": hora_fmt,
                "Assunto": subject, 
                "Agente": nome_agente,
                "Link": link
            })
        
        if hist_dados:
            st.data_editor(
                pd.DataFrame(hist_dados),
                column_config={
                    "Link": st.column_config.LinkColumn("Ticket", display_text="Abrir"),
                    "Assunto": st.column_config.TextColumn("Resumo", width="large")
                },
                hide_index=True,
                disabled=True,
                use_container_width=True,
                key=f"hist_{int(time.time())}" 
            )
        else:
            st.info("Sem conversas no período.")

    st.markdown("---")
    with st.expander("ℹ️ **Legenda e Ações**"):
        st.markdown("""
        **💬 Intercom (Tickets)**
        * 🟢/🔴 **Status Int.:** Online ou Ausente (Away).
        * ⚠️ **Sobrecarga:** Agente com 10+ tickets abertos.
        * ⚡ **Alta Demanda:** Agente recebeu 3+ tickets em 30min.
        
        **📞 Baldussi (Telefonia)**
        * 📞 **Em ligação (mm:ss):** Falando agora, com o tempo da ligação.
        * ⚪ **Sem ligação:** Nenhuma ligação em andamento.
        * **📞 Ligações:** Ligações recebidas e atendidas no período (não conta abandono na URA).
        * **📤 Discadas:** Ligações que o agente fez, no formato atendidas/tentativas (ex.: 3/5). Não conta ligação interna entre ramais.
        * Numa transferência, a ligação aparece em quem a iniciou; quem recebeu aparece só no histórico.
        """)

atualizar_painel()
