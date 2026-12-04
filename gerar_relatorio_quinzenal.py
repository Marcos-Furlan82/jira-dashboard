#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Gerador Automático de Status Report Quinzenal (Projetos de Implantação)
-----------------------------------------------------------------------
- 1º relatório oficial: considera Jira (somente projeto IL) + ClickUp (LEXOS),
  com deduplicação automática de projetos presentes em ambas as plataformas.
- A partir do 2º relatório oficial: considera somente ClickUp (LEXOS).
- Período: todos os projetos que estiveram ativos nos últimos 15 dias
  (em aberto ou encerrados/concluídos/cancelados dentro da janela).
- Resumo de comentários e evoluções via Gemini API.
- Salva planilha Excel (.xlsx) formatada com 2 abas na pasta `Relatórios/`:
    1) Status Geral
    2) Projetos Críticos
"""

import argparse
import json
import math
import os
import re
import sys
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone

import openpyxl
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
import requests
from requests.auth import HTTPBasicAuth

# Garante saída UTF-8 sem buffer no console Windows/CI
if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", line_buffering=True)
    except Exception:
        pass

# Carrega variáveis de ambiente do .env / Streamlit secrets via jira_config
from jira_config import CLICKUP_TOKEN, EMAIL, JIRA_URL, TOKEN, load_env

load_env()

# ==============================================================================
# CONSTANTES E CONFIGURAÇÕES
# ==============================================================================
ROOT_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(ROOT_DIR, "relatorio_quinzenal_config.json")
OUTPUT_DIR = os.path.join(ROOT_DIR, "Relatórios")

BRT = timezone(timedelta(hours=-3))

# Jira — Projeto IL
JIRA_PROJECT_KEY = "IL"
JIRA_FIELDS = ",".join([
    "summary",
    "status",
    "assignee",
    "issuetype",
    "labels",
    "created",
    "updated",
    "resolutiondate",
    "duedate",
    "statuscategorychangedate",
    "customfield_10015",  # Data de início
    "customfield_10135",  # ERP
    "customfield_10155",  # Data Go Live
    "customfield_10272",  # ISM / Categoria
    "customfield_10278",  # Integradora (Parceiro)
    "customfield_10412",  # Motivo atraso (texto)
    "customfield_10445",  # Tipo de atraso
    "customfield_10751",  # Resumo Criticidade - CSM
    "customfield_10883",  # Motivo do Impedimento
    "customfield_10916",  # Temperatura
    "customfield_10949",  # Motivo criticidade
    "customfield_10095",  # Motivo do cancelamento
])

# ClickUp — Espaço LEXOS
CLICKUP_DEFAULT_TEAM_ID = "9013769349"
CLICKUP_LEXOS_SPACE_ID = "901313848838"

# Mapeamento de esforço idêntico ao app.py (EFFORT_DATA)
EFFORT_DATA = [
    {"status": "Novos projetos", "horas": 0.33},
    {"status": "Aderência", "horas": 6.50},
    {"status": "Implantação ERP", "horas": 6.00},
    {"status": "Conectar contas", "horas": 1.00},
    {"status": "Importar produtos", "horas": 6.50},
    {"status": "Análise de Erros", "horas": 6.50},
    {"status": "Validação do cliente", "horas": 1.50},
    {"status": "Enviar Treinamento", "horas": 4.00},
    {"status": "Reunião tira dúvidas", "horas": 2.00},
    {"status": "Teste de pedido", "horas": 5.00},
    {"status": "Termo pre Golive", "horas": 5.00},
    {"status": "Acompanhamento", "horas": 19.00},
    {"status": "Concluído", "horas": 0.00},
]
TOTAL_HOURS = sum(d["horas"] for d in EFFORT_DATA)

# Parceiros considerados internos (não caracterizam terceiro)
INTERNAL_PARTNER_VALUES = {
    "",
    "none",
    "null",
    "lexos",
    "totvs",
    "interno",
    "nao informado",
    "nao possui",
    "nenhum",
    "sem parceiro",
    "sem integrador",
    "-",
}

# Parceiros terceiros conhecidos (usado como fallback no campo ERP do Jira)
KNOWN_THIRD_PARTY_KEYWORDS = [
    "gruppe",
    "grupee",
    "atos",
    "sirius",
    "gaben",
    "ipaas",
    "parceiro",
]

GEMINI_MODEL_CANDIDATES = [
    "gemini-2.5-flash",
    "gemini-3.1-flash-lite-preview",
    "gemini-flash-latest",
]


# ==============================================================================
# UTILITÁRIOS DE TEXTO, DATAS E REGRAS DE NEGÓCIO
# ==============================================================================
def normalize_text(txt: str) -> str:
    if not txt:
        return ""
    return (
        "".join(
            c
            for c in unicodedata.normalize("NFD", str(txt))
            if unicodedata.category(c) != "Mn"
        )
        .lower()
        .strip()
    )


def normalize_project_key(name: str) -> str:
    """Chave normalizada para deduplicar projetos entre Jira e ClickUp."""
    s = normalize_text(name)
    # Remove sufixos comuns de origem e códigos de proposta TOTVS (ex: - tfev71 - totvs)
    s = re.sub(r"\b(totvs|inbound)\b", " ", s)
    s = re.sub(r"\b[a-z0-9]{6}\b", " ", s)
    s = re.sub(r"[^a-z0-9\s]", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def extract_adf_text(node) -> str:
    """Extrai texto legível de documentos Atlassian Document Format (ADF)."""
    if node is None:
        return ""
    if isinstance(node, str):
        return node.strip()
    if isinstance(node, list):
        return "\n".join(filter(None, (extract_adf_text(item) for item in node))).strip()
    if isinstance(node, dict):
        ntype = node.get("type")
        if ntype == "text":
            return node.get("text", "")
        if ntype == "hardBreak":
            return "\n"
        if ntype == "mention":
            return node.get("attrs", {}).get("text", "")
        if ntype in ("inlineCard", "blockCard"):
            return node.get("attrs", {}).get("url", "")
        content = node.get("content", [])
        if ntype in ("paragraph", "heading", "listItem", "blockquote"):
            parts = [extract_adf_text(c) for c in content]
            return "".join(parts).strip()
        parts = [extract_adf_text(c) for c in content]
        return "\n".join(filter(None, parts)).strip()
    return str(node).strip()


def parse_jira_date(val) -> datetime | None:
    if not val:
        return None
    try:
        return datetime.strptime(str(val)[:10], "%Y-%m-%d").replace(tzinfo=BRT)
    except Exception:
        return None


def parse_jira_datetime(val) -> datetime | None:
    if not val:
        return None
    s = str(val)
    try:
        # Ex: 2026-11-20T14:35:12.123-0300
        if len(s) >= 24 and (s[-5] in ("+", "-")):
            s = s[:-2] + ":" + s[-2:]
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return dt.astimezone(BRT)
    except Exception:
        return parse_jira_date(val)


def parse_ms_datetime(val) -> datetime | None:
    if not val:
        return None
    try:
        return datetime.fromtimestamp(int(val) / 1000.0, tz=BRT)
    except Exception:
        return None


def get_remaining_effort(status_name: str) -> tuple[float, float]:
    """
    Calcula esforço restante (horas, %) com base em EFFORT_DATA (app.py),
    incluindo mapeamento das fases do Jira e do ClickUp.
    """
    status_norm = normalize_text(status_name)

    mapping_fix = {
        # Jira (app.py)
        "iniciado": "conectar contas",
        "implantando erp": "implantacao erp",
        "concluido": "concluido",
        "done": "concluido",
        "finalizado": "concluido",
        "expansao": "acompanhamento",
        "golive": "acompanhamento",
        "go-live": "acompanhamento",
        "go live": "acompanhamento",
        # ClickUp (📈 Fase Lexos e status)
        "nao iniciado": "novos projetos",
        "open": "novos projetos",
        "to do": "novos projetos",
        "onboarding": "novos projetos",
        "levantamento": "aderencia",
        "setup": "conectar contas",
        "em andamento": "conectar contas",
        "impedido": "conectar contas",
        "treinamento": "enviar treinamento",
        "pre go live": "termo pre golive",
        "pre-go live": "termo pre golive",
        "pre golive": "termo pre golive",
        "suporte": "acompanhamento",
    }
    status_target = mapping_fix.get(status_norm, status_norm)

    found_idx = -1
    for i, d in enumerate(EFFORT_DATA):
        if normalize_text(d["status"]) == status_target:
            found_idx = i
            break

    if found_idx == -1:
        if any(term in status_norm for term in ["conclu", "finaliz", "done"]):
            return 0.0, 0.0
        return TOTAL_HOURS, 100.0

    remaining_h = sum(d["horas"] for d in EFFORT_DATA[found_idx:])
    remaining_p = (remaining_h / TOTAL_HOURS) * 100.0
    return round(remaining_h, 2), round(remaining_p, 1)


def compute_progress_fraction(fase: str, is_concluido: bool, is_cancelado: bool) -> float:
    """Retorna andamento concluído como fração [0.0, 1.0] (100% - % restante)."""
    if is_concluido:
        return 1.0
    if is_cancelado:
        return 0.0
    _, remaining_p = get_remaining_effort(fase)
    progress = max(0.0, min(100.0, 100.0 - remaining_p))
    return round(progress / 100.0, 4)


def classify_product(project_name: str, tags_text: str = "") -> str:
    """
    Regra de Produto:
    - Se houver 'Full' ou 'Fulfilment'/'Fulfillment' -> Fulfillment
    - Se houver 'Conciliador' -> Conciliador
    - Caso contrário -> Lexos Hub
    """
    combined = normalize_text(f"{project_name} {tags_text}")
    has_full = bool(
        re.search(r"\bfulfil+ment\b", combined) or re.search(r"\bfull\b", combined)
    )
    has_conciliador = "conciliador" in combined

    if has_full and has_conciliador:
        return "Fulfillment / Conciliador"
    if has_full:
        return "Fulfillment"
    if has_conciliador:
        return "Conciliador"
    return "Lexos Hub"


def classify_responsavel(parceiro_raw: str, erp_raw: str = "") -> tuple[str, str]:
    """
    Determina 'Interno' ou 'Interno + Terceiro' a partir do campo Parceiro Integrador.
    Retorna (classificacao, nome_parceiro_terceiro_ou_vazio).
    """
    terceiros = []
    if parceiro_raw:
        parts = [p.strip() for p in re.split(r"[,;/]", str(parceiro_raw)) if p.strip()]
        for p in parts:
            if normalize_text(p) not in INTERNAL_PARTNER_VALUES:
                terceiros.append(p)

    # Fallback para Jira onde integradora às vezes aparece no campo ERP (ex: PROTHEUS GRUPEE)
    if not terceiros and erp_raw:
        erp_norm = normalize_text(erp_raw)
        for kw in KNOWN_THIRD_PARTY_KEYWORDS:
            if kw in erp_norm:
                terceiros.append(erp_raw.strip())
                break

    if terceiros:
        return "Interno + Terceiro", ", ".join(dict.fromkeys(terceiros))
    return "Interno", ""


def build_status_display(
    fase: str,
    is_concluido: bool,
    is_cancelado: bool,
    is_pausado: bool,
    is_atrasado: bool,
) -> str:
    if is_concluido:
        return "Concluído (no período)"
    if is_cancelado:
        return "Cancelado (no período)"
    flags = []
    if is_pausado:
        flags.append("Impedido")
    if is_atrasado:
        flags.append("Atrasado")
    if flags:
        return f"{fase} ({' / '.join(flags)})"
    return fase


# ==============================================================================
# EXTRAÇÃO JIRA (PROJETO IL)
# ==============================================================================
def fetch_jira_comments(issue_key: str, start_dt: datetime) -> list[str]:
    auth = HTTPBasicAuth(EMAIL, TOKEN)
    url = f"{JIRA_URL}rest/api/3/issue/{issue_key}/comment"
    try:
        r = requests.get(
            url,
            headers={"Accept": "application/json"},
            params={"orderBy": "-created", "maxResults": 15},
            auth=auth,
            timeout=20,
        )
        if r.status_code != 200:
            return []
        comments = r.json().get("comments", [])
    except Exception:
        return []

    recent = []
    older = []
    for c in comments:
        created_dt = parse_jira_datetime(c.get("created"))
        author = c.get("author", {}).get("displayName", "Usuário")
        body = extract_adf_text(c.get("body"))
        if not body:
            continue
        body_clean = re.sub(r"\s+", " ", body).strip()[:600]
        dt_str = created_dt.strftime("%d/%m/%Y") if created_dt else ""
        entry = f"[{dt_str}] {author}: {body_clean}"
        if created_dt and created_dt >= start_dt:
            recent.append(entry)
        else:
            older.append(entry)

    if recent:
        # Ordem cronológica (mais antigo -> mais recente dentro da quinzena)
        return list(reversed(recent))[:8]
    # Se não houve comentário na quinzena, pega os 2 últimos como contexto anterior
    return [f"(Anterior à quinzena) {e}" for e in reversed(older[:2])]


def fetch_jira_il_projects(start_dt: datetime, end_dt: datetime) -> list[dict]:
    if not TOKEN:
        print("⚠️  JIRA_TOKEN não configurado; pulando coleta do Jira.")
        return []

    auth = HTTPBasicAuth(EMAIL, TOKEN)
    url = f"{JIRA_URL}rest/api/3/search/jql"
    headers = {"Accept": "application/json"}
    all_issues = []
    next_token = None

    print("🔎 Buscando projetos do Jira (IL)...")
    while True:
        params = {
            "jql": f'project = "{JIRA_PROJECT_KEY}" AND issuetype = "História" ORDER BY updated DESC',
            "maxResults": 100,
            "fields": JIRA_FIELDS,
            "expand": "changelog",
        }
        if next_token:
            params["nextPageToken"] = next_token

        r = requests.get(url, headers=headers, params=params, auth=auth, timeout=30)
        if r.status_code != 200:
            print(f"❌ Erro ao consultar Jira: {r.status_code} - {r.text[:200]}")
            break

        data = r.json()
        batch = data.get("issues", [])
        all_issues.extend(batch)
        next_token = data.get("nextPageToken")
        if not next_token or not batch:
            break

    print(f"   Total de Histórias no Jira IL: {len(all_issues)}")
    projects = []
    today_date = end_dt.date()

    for issue in all_issues:
        f = issue.get("fields", {})
        key = issue.get("key", "")
        summary = (f.get("summary") or "").strip()
        fase = f.get("status", {}).get("name", "Não informado")
        st_cat = f.get("status", {}).get("statusCategory", {}).get("key", "indeterminate")
        fase_norm = normalize_text(fase)

        is_cancelado = "cancel" in fase_norm
        is_concluido = (st_cat == "done" and not is_cancelado) or any(
            k in fase_norm for k in ("conclu", "finaliz")
        )

        created_dt = parse_jira_datetime(f.get("created"))
        updated_dt = parse_jira_datetime(f.get("updated"))
        res_dt = parse_jira_datetime(f.get("resolutiondate"))
        sc_dt = parse_jira_datetime(f.get("statuscategorychangedate"))
        due_dt = parse_jira_date(f.get("duedate"))
        go_live_dt = parse_jira_date(f.get("customfield_10155"))

        # Filtro: esteve ativo dentro do período [start_dt, end_dt]
        if created_dt and created_dt > end_dt:
            continue

        closed_ref = res_dt or sc_dt
        if is_concluido or is_cancelado:
            in_period = (
                (closed_ref is not None and start_dt <= closed_ref <= end_dt)
                or (go_live_dt is not None and start_dt <= go_live_dt <= end_dt)
            )
            if not in_period:
                continue

        # Labels e flags
        labels = f.get("labels", []) or []
        labels_upper = " ".join(l.upper() for l in labels)

        # Temperatura
        temp_raw = f.get("customfield_10916")
        temperatura = temp_raw.get("value", "Estável") if isinstance(temp_raw, dict) else "Estável"
        if temperatura == "Normal":
            temperatura = "Estável"

        # Motivo Impedimento / Pausa
        imp_raw = f.get("customfield_10883")
        motivo_imp = ""
        if isinstance(imp_raw, dict):
            motivo_imp = imp_raw.get("value", "")
            child = imp_raw.get("child")
            if isinstance(child, dict) and child.get("value"):
                motivo_imp = f"{motivo_imp} - {child.get('value')}"

        is_pausado = (
            ("PAUSAD" in labels_upper)
            or ("IMPEDID" in labels_upper)
            or (normalize_text(temperatura) == "pausado")
            or (bool(motivo_imp) and normalize_text(motivo_imp) not in ("nao informado", "sem impedimento"))
        )

        is_critico = (
            normalize_text(temperatura) == "critico"
            or "CRÍTICO" in labels_upper
            or "CRITICO" in labels_upper
        )

        # Atraso
        is_atrasado = (
            due_dt is not None
            and today_date > due_dt.date()
            and go_live_dt is None
            and not is_concluido
            and not is_cancelado
        )
        dias_atraso = (today_date - due_dt.date()).days if (is_atrasado and due_dt) else 0

        tipo_atraso_raw = f.get("customfield_10445")
        tipo_atraso = (
            tipo_atraso_raw.get("value", "")
            if isinstance(tipo_atraso_raw, dict)
            else (str(tipo_atraso_raw) if tipo_atraso_raw else "")
        )
        motivo_atraso_det = extract_adf_text(f.get("customfield_10412"))

        # Criticidade
        crit_raw = f.get("customfield_10949")
        if isinstance(crit_raw, list):
            motivo_crit = ", ".join(
                o.get("value", "") for o in crit_raw if isinstance(o, dict) and o.get("value")
            )
        elif isinstance(crit_raw, dict):
            motivo_crit = crit_raw.get("value", "")
        else:
            motivo_crit = str(crit_raw) if crit_raw else ""

        resumo_crit_csm = extract_adf_text(f.get("customfield_10751"))
        if "descreva a criticidade do seu cliente aqui" in normalize_text(resumo_crit_csm):
            resumo_crit_csm = ""
        motivo_cancel = extract_adf_text(f.get("customfield_10095"))

        # ERP e Parceiro Integrador
        erp_raw = f.get("customfield_10135")
        erp_val = erp_raw.get("value", "") if isinstance(erp_raw, dict) else (str(erp_raw) if erp_raw else "")

        integ_raw = f.get("customfield_10278")
        if isinstance(integ_raw, dict):
            parceiro_val = integ_raw.get("value", "")
        elif isinstance(integ_raw, list):
            parceiro_val = ", ".join(
                x.get("value", str(x)) if isinstance(x, dict) else str(x) for x in integ_raw
            )
        else:
            parceiro_val = str(integ_raw) if integ_raw else ""

        # Mudanças de fase nos últimos 15 dias (via changelog)
        phase_changes = []
        for h in issue.get("changelog", {}).get("histories", []):
            h_dt = parse_jira_datetime(h.get("created"))
            if h_dt and h_dt >= start_dt:
                for item in h.get("items", []):
                    if item.get("field") == "status":
                        phase_changes.append(
                            f"[{h_dt.strftime('%d/%m')}] Fase: {item.get('fromString')} -> {item.get('toString')}"
                        )

        responsavel, parceiro_terceiro = classify_responsavel(parceiro_val, erp_val)
        produto = classify_product(summary, " ".join(labels))
        andamento = compute_progress_fraction(fase, is_concluido, is_cancelado)

        projects.append({
            "uid": f"JIRA:{key}",
            "origem": "Jira (IL)",
            "key": key,
            "projeto": summary,
            "norm_key": normalize_project_key(summary),
            "produto": produto,
            "fase": fase,
            "status_display": build_status_display(fase, is_concluido, is_cancelado, is_pausado, is_atrasado),
            "andamento": andamento,
            "responsavel": responsavel,
            "parceiro_terceiro": parceiro_terceiro,
            "is_concluido": is_concluido,
            "is_cancelado": is_cancelado,
            "is_pausado": is_pausado,
            "is_atrasado": is_atrasado,
            "is_critico": is_critico,
            "temperatura": temperatura,
            "dias_atraso": dias_atraso,
            "motivo_impedimento": motivo_imp,
            "tipo_atraso": tipo_atraso,
            "motivo_atraso_det": motivo_atraso_det,
            "motivo_criticidade": motivo_crit,
            "resumo_crit_extra": resumo_crit_csm,
            "motivo_cancelamento": motivo_cancel,
            "mudancas_fase_15d": phase_changes,
            "comentarios": [],
            "updated_dt": updated_dt,
        })

    print(f"   Projetos Jira IL ativos no período: {len(projects)}")

    # Coleta comentários em paralelo
    if projects:
        print("   Coletando comentários do Jira em paralelo...")
        with ThreadPoolExecutor(max_workers=8) as ex:
            future_map = {
                ex.submit(fetch_jira_comments, p["key"], start_dt): p for p in projects
            }
            for fut in as_completed(future_map):
                p = future_map[fut]
                try:
                    p["comentarios"] = fut.result()
                except Exception:
                    p["comentarios"] = []

    return projects


# ==============================================================================
# EXTRAÇÃO CLICKUP (ESPAÇO LEXOS)
# ==============================================================================
def get_clickup_headers() -> dict:
    return {"Authorization": CLICKUP_TOKEN, "Content-Type": "application/json"}


def fetch_clickup_comments(task_id: str, start_dt: datetime) -> list[str]:
    url = f"https://api.clickup.com/api/v2/task/{task_id}/comment"
    try:
        r = requests.get(url, headers=get_clickup_headers(), timeout=20)
        if r.status_code != 200:
            return []
        comments = r.json().get("comments", [])
    except Exception:
        return []

    recent = []
    older = []
    for c in comments:
        dt = parse_ms_datetime(c.get("date"))
        user = c.get("user", {}).get("username", "Usuário")
        text = re.sub(r"\s+", " ", (c.get("comment_text") or "").strip())[:600]
        if not text:
            continue
        dt_str = dt.strftime("%d/%m/%Y") if dt else ""
        entry = f"[{dt_str}] {user}: {text}"
        if dt and dt >= start_dt:
            recent.append(entry)
        else:
            older.append(entry)

    if recent:
        return list(reversed(recent))[:8]
    return [f"(Anterior à quinzena) {e}" for e in reversed(older[:2])]


def fetch_clickup_lexos_projects(start_dt: datetime, end_dt: datetime) -> list[dict]:
    if not CLICKUP_TOKEN:
        print("⚠️  CLICKUP_TOKEN não configurado; pulando coleta do ClickUp.")
        return []

    headers = get_clickup_headers()
    # Descobre team_id dinamicamente com fallback seguro
    team_id = CLICKUP_DEFAULT_TEAM_ID
    try:
        rt = requests.get("https://api.clickup.com/api/v2/team", headers=headers, timeout=15)
        if rt.status_code == 200:
            teams = rt.json().get("teams", [])
            if teams:
                team_id = teams[0]["id"]
    except Exception:
        pass

    print("🔎 Buscando projetos do ClickUp (LEXOS)...")
    all_tasks = []
    page = 0
    while True:
        url = f"https://api.clickup.com/api/v2/team/{team_id}/task"
        params = {
            "space_ids[]": [CLICKUP_LEXOS_SPACE_ID],
            "include_closed": "true",
            "subtasks": "false",
            "page": page,
        }
        r = requests.get(url, headers=headers, params=params, timeout=30)
        if r.status_code != 200:
            print(f"❌ Erro ClickUp API pág. {page}: {r.status_code} - {r.text[:200]}")
            break
        batch = r.json().get("tasks", [])
        if not batch:
            break
        all_tasks.extend(batch)
        if len(batch) < 100:
            break
        page += 1

    print(f"   Total de tarefas retornadas do ClickUp LEXOS: {len(all_tasks)}")

    # Agrupa por lista (cada lista = 1 projeto/cliente), ignorando pasta MODELOS
    lists_dict = {}
    for t in all_tasks:
        f_name = t.get("folder", {}).get("name", "Sem Pasta")
        if f_name.strip().upper() == "MODELOS":
            continue
        l_id = t.get("list", {}).get("id")
        l_name = t.get("list", {}).get("name")
        if not l_id:
            continue
        lists_dict.setdefault(l_id, {"folder": f_name, "list_name": l_name, "tasks": []})
        lists_dict[l_id]["tasks"].append(t)

    projects = []
    today_date = end_dt.date()

    for _, linfo in lists_dict.items():
        f_name = linfo["folder"]
        l_name = (linfo["list_name"] or "").strip()

        # Identifica tarefa principal do projeto (mesma regra do clickup_integration.py)
        match = None
        for t in linfo["tasks"]:
            if (t.get("name") or "").strip().lower() == l_name.lower():
                match = t
                break
        if not match:
            candidates = [
                t
                for t in linfo["tasks"]
                if (t.get("name") or "").strip().upper() not in ("PENDÊNCIAS", "PENDENCIAS", "TICKET")
                and not (t.get("name") or "").strip().startswith("[TICKET]")
                and not (t.get("name") or "").strip().startswith("[EXPEDITE]")
            ]
            match = candidates[0] if candidates else (linfo["tasks"][0] if linfo["tasks"] else None)

        if not match:
            continue

        t = match
        task_id = t.get("id", "")
        status_info = t.get("status", {})
        status_name = (status_info.get("status") or "não iniciado").strip().lower()
        status_type = status_info.get("type", "")

        is_cancelado = (
            f_name.strip().upper() == "CANCELADOS"
            or status_name in ("cancelado", "canceled", "cancelled")
        )
        is_concluido = (not is_cancelado) and (
            f_name.strip().upper() == "CONCLUÍDOS"
            or status_type == "closed"
            or status_name in ("concluído", "concluido", "finalizado", "closed", "done")
        )

        created_dt = parse_ms_datetime(t.get("date_created"))
        updated_dt = parse_ms_datetime(t.get("date_updated"))
        closed_dt = parse_ms_datetime(t.get("date_closed"))
        due_dt = parse_ms_datetime(t.get("due_date"))

        # Extração de Custom Fields
        cf_map = {}
        for cf in t.get("custom_fields", []):
            cf_name = cf.get("name")
            cf_val = cf.get("value")
            cf_type = cf.get("type")

            if cf_type == "drop_down" and cf_val is not None and "type_config" in cf:
                opts = cf["type_config"].get("options", [])
                if isinstance(cf_val, int) and 0 <= cf_val < len(opts):
                    cf_map[cf_name] = opts[cf_val].get("name")
                else:
                    # Alguns dropdowns trazem orderindex ou id
                    found = next(
                        (o.get("name") for o in opts if str(o.get("id")) == str(cf_val) or str(o.get("orderindex")) == str(cf_val)),
                        str(cf_val),
                    )
                    cf_map[cf_name] = found
            elif cf_type == "labels" and cf_val is not None and "type_config" in cf:
                opts = {
                    o.get("id"): (o.get("label") or o.get("name"))
                    for o in cf["type_config"].get("options", [])
                }
                if isinstance(cf_val, list):
                    label_names = [str(opts.get(v, v)) for v in cf_val if opts.get(v, v)]
                    cf_map[cf_name] = ", ".join(label_names)
                else:
                    cf_map[cf_name] = str(opts.get(cf_val, cf_val))
            elif cf_type == "date" and cf_val is not None:
                cf_map[cf_name] = parse_ms_datetime(cf_val)
            else:
                cf_map[cf_name] = cf_val

        go_live_dt = cf_map.get("Data Go Live")

        # Filtro: esteve ativo dentro do período [start_dt, end_dt]
        if created_dt and created_dt > end_dt:
            continue

        if is_concluido or is_cancelado:
            closed_ref = closed_dt or updated_dt
            in_period = (
                (closed_ref is not None and start_dt <= closed_ref <= end_dt)
                or (go_live_dt is not None and start_dt <= go_live_dt <= end_dt)
            )
            if not in_period:
                continue

        tags = [tg.get("name") for tg in t.get("tags", []) if tg.get("name")]
        tags_str = ", ".join(tags)

        temperatura = cf_map.get("Temperatura") or "Estável"
        if temperatura == "Normal":
            temperatura = "Estável"

        fase_lexos = cf_map.get("📈 Fase Lexos")
        if is_cancelado:
            fase = "Cancelado"
        elif is_concluido:
            fase = "Concluído"
        elif fase_lexos:
            fase = str(fase_lexos)
        else:
            fase = status_name.title()

        motivo_imp = cf_map.get("⛔ Impedimento LEXOS") or ""
        if normalize_text(motivo_imp) in ("nao informado", "sem impedimento"):
            motivo_imp = ""
        impeditivo_flag = cf_map.get("⚠️ Impeditivo?") is True
        is_pausado = (
            status_name == "impedido"
            or impeditivo_flag
            or normalize_text(temperatura) == "pausado"
            or bool(motivo_imp)
        )

        is_critico = (
            normalize_text(temperatura) == "critico"
            or "CRITICO" in tags_str.upper()
            or "CRÍTICO" in tags_str.upper()
        )

        is_atrasado = (
            due_dt is not None
            and today_date > due_dt.date()
            and go_live_dt is None
            and not is_concluido
            and not is_cancelado
        )
        dias_atraso = (today_date - due_dt.date()).days if (is_atrasado and due_dt) else 0

        tipo_atraso = cf_map.get("Tipo Atraso") or ""
        motivo_atraso_det = str(cf_map.get("Motivo atraso") or "").strip()
        motivo_crit = cf_map.get("Motivo Criticidade") or ""
        motivo_cancel = str(cf_map.get("Motivo Cancelamento") or "").strip()

        parceiro_val = cf_map.get("Parceiro") or ""
        erp_val = cf_map.get("ERP") or ""

        responsavel, parceiro_terceiro = classify_responsavel(parceiro_val, erp_val)
        produto = classify_product(l_name, tags_str)
        andamento = compute_progress_fraction(fase, is_concluido, is_cancelado)

        projects.append({
            "uid": f"CU:{task_id}",
            "origem": "ClickUp (LEXOS)",
            "key": task_id,
            "projeto": l_name,
            "norm_key": normalize_project_key(l_name),
            "produto": produto,
            "fase": fase,
            "status_display": build_status_display(fase, is_concluido, is_cancelado, is_pausado, is_atrasado),
            "andamento": andamento,
            "responsavel": responsavel,
            "parceiro_terceiro": parceiro_terceiro,
            "is_concluido": is_concluido,
            "is_cancelado": is_cancelado,
            "is_pausado": is_pausado,
            "is_atrasado": is_atrasado,
            "is_critico": is_critico,
            "temperatura": temperatura,
            "dias_atraso": dias_atraso,
            "motivo_impedimento": motivo_imp,
            "tipo_atraso": tipo_atraso,
            "motivo_atraso_det": motivo_atraso_det,
            "motivo_criticidade": motivo_crit,
            "resumo_crit_extra": "",
            "motivo_cancelamento": motivo_cancel,
            "mudancas_fase_15d": [],
            "comentarios": [],
            "updated_dt": updated_dt,
        })

    print(f"   Projetos ClickUp LEXOS ativos no período: {len(projects)}")

    if projects:
        print("   Coletando comentários do ClickUp em paralelo...")
        with ThreadPoolExecutor(max_workers=8) as ex:
            future_map = {
                ex.submit(fetch_clickup_comments, p["key"], start_dt): p for p in projects
            }
            for fut in as_completed(future_map):
                p = future_map[fut]
                try:
                    p["comentarios"] = fut.result()
                except Exception:
                    p["comentarios"] = []

    return projects


# ==============================================================================
# CONSOLIDAÇÃO E DEDUPLICAÇÃO (JIRA + CLICKUP NO 1º RELATÓRIO)
# ==============================================================================
def merge_jira_and_clickup(jira_projects: list[dict], cu_projects: list[dict]) -> list[dict]:
    """
    Combina projetos do ClickUp e Jira sem duplicidade.
    Quando o mesmo projeto existe nas duas plataformas, prioriza ClickUp
    e enriquece com comentários/campos que só estejam no Jira.
    """
    merged_by_key = {}
    for p in cu_projects:
        nk = p["norm_key"] or p["uid"]
        merged_by_key[nk] = p

    duplicates = 0
    for jp in jira_projects:
        nk = jp["norm_key"] or jp["uid"]
        # Tenta correspondência exata pela chave normalizada
        target = merged_by_key.get(nk)

        # Tenta correspondência por contenção para nomes longos (>= 12 chars)
        if not target and len(nk) >= 12:
            for existing_nk, existing_p in merged_by_key.items():
                if len(existing_nk) >= 12 and (nk in existing_nk or existing_nk in nk):
                    target = existing_p
                    break

        if target:
            duplicates += 1
            target["origem"] = "ClickUp + Jira"
            # Enriquece campos vazios no ClickUp com dados do Jira
            if not target["motivo_impedimento"] and jp["motivo_impedimento"]:
                target["motivo_impedimento"] = jp["motivo_impedimento"]
            if not target["motivo_criticidade"] and jp["motivo_criticidade"]:
                target["motivo_criticidade"] = jp["motivo_criticidade"]
            if not target["motivo_atraso_det"] and jp["motivo_atraso_det"]:
                target["motivo_atraso_det"] = jp["motivo_atraso_det"]
            if not target["resumo_crit_extra"] and jp["resumo_crit_extra"]:
                target["resumo_crit_extra"] = jp["resumo_crit_extra"]
            if target["responsavel"] == "Interno" and jp["responsavel"] == "Interno + Terceiro":
                target["responsavel"] = "Interno + Terceiro"
                target["parceiro_terceiro"] = jp["parceiro_terceiro"]
            if jp["is_critico"]:
                target["is_critico"] = True
                target["temperatura"] = "Crítico"
            if jp["mudancas_fase_15d"]:
                target["mudancas_fase_15d"].extend(jp["mudancas_fase_15d"])
            # Se ClickUp não teve comentários recentes, aproveita os do Jira
            cu_has_recent = any(not c.startswith("(Anterior") for c in target["comentarios"])
            jira_has_recent = any(not c.startswith("(Anterior") for c in jp["comentarios"])
            if jira_has_recent and not cu_has_recent:
                target["comentarios"] = jp["comentarios"]
            elif jira_has_recent and cu_has_recent:
                target["comentarios"] = (target["comentarios"] + jp["comentarios"])[:10]
        else:
            merged_by_key[nk] = jp

    if duplicates:
        print(f"   Deduplicação Jira x ClickUp: {duplicates} projetos unificados.")

    return list(merged_by_key.values())


# ==============================================================================
# RESUMO VIA GEMINI API (EM LOTES, COM FALLBACK DETERMINÍSTICO)
# ==============================================================================
def build_deterministic_observation(p: dict) -> tuple[str, str]:
    """Fallback estruturado caso não haja Gemini API ou ocorra falha no lote."""
    partes = []

    if p["mudancas_fase_15d"]:
        partes.append("Evoluções: " + "; ".join(p["mudancas_fase_15d"][-2:]))
    elif p["is_concluido"]:
        partes.append("Evoluções: Projeto concluído dentro do período analisado.")
    elif p["is_cancelado"]:
        mc = f" ({p['motivo_cancelamento']})" if p["motivo_cancelamento"] else ""
        partes.append(f"Cancelado no período{mc}.")
    elif p["comentarios"]:
        ultimo = p["comentarios"][-1]
        if ultimo.startswith("(Anterior"):
            partes.append("Evoluções: Sem novas atualizações na quinzena. Último registro: " + ultimo[:220])
        else:
            partes.append("Evoluções: " + ultimo[:240])
    else:
        partes.append("Evoluções: Sem comentários registrados nos últimos 15 dias.")

    if p["is_pausado"] or p["motivo_impedimento"]:
        imp = p["motivo_impedimento"] or "Projeto sinalizado como impedido/pausado"
        partes.append(f"Impedimentos: {imp}.")

    if p["is_atrasado"] or p["tipo_atraso"] or p["motivo_atraso_det"]:
        det = []
        if p["dias_atraso"] > 0:
            det.append(f"{p['dias_atraso']} dias em atraso")
        if p["tipo_atraso"]:
            det.append(p["tipo_atraso"])
        if p["motivo_atraso_det"]:
            det.append(p["motivo_atraso_det"][:200])
        partes.append("Atrasos/Motivos: " + " — ".join(det) + ".")

    if p["parceiro_terceiro"]:
        partes.append(f"Parceiro integrador: {p['parceiro_terceiro']}.")

    obs = " ".join(partes)

    crit_parts = []
    if p["motivo_criticidade"]:
        crit_parts.append(p["motivo_criticidade"])
    if p["resumo_crit_extra"]:
        crit_parts.append(p["resumo_crit_extra"][:250])
    if not crit_parts:
        if p["motivo_impedimento"]:
            crit_parts.append(f"Impedimento: {p['motivo_impedimento']}")
        if p["tipo_atraso"] or p["dias_atraso"] > 0:
            dias_txt = f" ({p['dias_atraso']}d)" if p["dias_atraso"] > 0 else ""
            crit_parts.append(f"Atraso{dias_txt}: {p['tipo_atraso'] or 'Prazo excedido'}")
    motivo_crit_txt = " | ".join(crit_parts) if crit_parts else "Projeto classificado como Crítico na plataforma (verificar comentários)."

    return obs, motivo_crit_txt


def call_gemini_batch(api_key: str, batch_payload: list[dict], period_label: str) -> dict[str, dict]:
    prompt = f"""Você é um PMO sênior de implantação da TOTVS/Lexos elaborando um Status Report Executivo quinzenal ({period_label}).

Para CADA projeto da lista JSON abaixo, analise os campos estruturados e os comentários e retorne um JSON válido (array de objetos) com exatamente estas chaves para cada item:
- "uid": exatamente o mesmo "uid" recebido
- "observacoes": texto objetivo e executivo em português (2 a 4 frases curtas, no máximo 420 caracteres), cobrindo explicitamente:
  1) Evoluções nos últimos 15 dias (se não houver comentários na quinzena, diga "Sem evoluções registradas nos comentários da quinzena" e mencione brevemente o último contexto se existir);
  2) Impedimentos (se houver, citando o motivo);
  3) Atrasos e motivos (se houver atraso ou motivo de atraso preenchido).
- "motivo_critico": somente se "is_critico" for true, escreva um resumo direto (1 a 2 frases, máx. 260 caracteres) explicando os motivos da criticidade com base no campo "motivo_criticidade", resumo CSM, impedimentos e comentários. Se "is_critico" for false, retorne "".

REGRAS ESTRITAS:
- Nunca invente fatos, datas ou nomes que não estejam nos dados fornecidos.
- Não use markdown (sem **, sem listas com *, sem quebras excessivas). Use texto limpo e claro.
- Retorne SOMENTE o array JSON.

PROJETOS:
{json.dumps(batch_payload, ensure_ascii=False)}
"""

    for model in GEMINI_MODEL_CANDIDATES:
        gen_cfg = {
            "temperature": 0.2,
            "responseMimeType": "application/json",
        }
        if model.startswith("gemini-2.5"):
            gen_cfg["thinkingConfig"] = {"thinkingBudget": 0}
        body = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": gen_cfg,
        }
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        for attempt in range(2):
            try:
                r = requests.post(url, params={"key": api_key}, json=body, timeout=45)
                if r.status_code == 429:
                    wait_s = 5 * (attempt + 1)
                    print(f"   ⏳ Rate limit ({model}), aguardando {wait_s}s...")
                    time.sleep(wait_s)
                    continue
                if r.status_code == 404:
                    break  # tenta próximo modelo
                if r.status_code != 200:
                    print(f"   ⚠️ Gemini HTTP {r.status_code} ({model}): {r.text[:140]}")
                    time.sleep(3)
                    continue

                data = r.json()
                candidates = data.get("candidates", [])
                if not candidates:
                    continue
                text = candidates[0].get("content", {}).get("parts", [{}])[0].get("text", "")
                if not text:
                    continue

                # Limpa cercas de código caso venham no retorno
                text_clean = text.strip()
                if text_clean.startswith("```"):
                    text_clean = re.sub(r"^```(?:json)?\s*", "", text_clean)
                    text_clean = re.sub(r"\s*```$", "", text_clean)

                parsed = json.loads(text_clean)
                if isinstance(parsed, dict) and "projetos" in parsed:
                    parsed = parsed["projetos"]
                if isinstance(parsed, list):
                    result = {}
                    for item in parsed:
                        if isinstance(item, dict) and item.get("uid"):
                            result[item["uid"]] = {
                                "observacoes": str(item.get("observacoes") or "").strip(),
                                "motivo_critico": str(item.get("motivo_critico") or "").strip(),
                            }
                    return result
            except Exception as e:
                print(f"   ⚠️ Erro Gemini ({model}, tentativa {attempt+1}): {e}")
                time.sleep(2)

    return {}


def enrich_with_gemini(projects: list[dict], period_label: str, use_ai: bool = True) -> None:
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()

    if not use_ai or not api_key:
        if use_ai and not api_key:
            print("⚠️  GEMINI_API_KEY não definida; usando resumo estruturado sem IA.")
        for p in projects:
            obs, crit = build_deterministic_observation(p)
            p["observacoes"] = obs
            p["motivo_critico_ia"] = crit
        return

    # Projetos com comentários ou textos detalhados vão para o Gemini;
    # projetos sem comentários recebem resumo estruturado imediato (sem desperdício de tokens/tempo).
    ai_targets = []
    for p in projects:
        has_rich_text = bool(
            p["comentarios"]
            or p["motivo_atraso_det"]
            or p["resumo_crit_extra"]
            or p["is_critico"]
        )
        if has_rich_text:
            ai_targets.append(p)
        else:
            obs, crit = build_deterministic_observation(p)
            p["observacoes"] = obs
            p["motivo_critico_ia"] = crit

    print(
        f"🤖 Gerando resumos executivos com Gemini para {len(ai_targets)} projetos "
        f"({len(projects) - len(ai_targets)} sem comentários preenchidos por regra estruturada)..."
    )
    batch_size = 15
    total_batches = math.ceil(len(ai_targets) / batch_size) if ai_targets else 0

    for b_idx in range(total_batches):
        batch = ai_targets[b_idx * batch_size : (b_idx + 1) * batch_size]
        payload = []
        for p in batch:
            payload.append({
                "uid": p["uid"],
                "projeto": p["projeto"],
                "status": p["status_display"],
                "andamento_pct": round(p["andamento"] * 100, 1),
                "responsavel": p["responsavel"],
                "parceiro_terceiro": p["parceiro_terceiro"],
                "is_critico": p["is_critico"],
                "is_pausado": p["is_pausado"],
                "is_atrasado": p["is_atrasado"],
                "dias_atraso": p["dias_atraso"],
                "motivo_impedimento": p["motivo_impedimento"],
                "tipo_atraso": p["tipo_atraso"],
                "motivo_atraso_det": p["motivo_atraso_det"][:400],
                "motivo_criticidade": p["motivo_criticidade"],
                "resumo_crit_extra": p["resumo_crit_extra"][:400],
                "motivo_cancelamento": p["motivo_cancelamento"][:300],
                "mudancas_fase_15d": p["mudancas_fase_15d"][-4:],
                "comentarios": p["comentarios"][-6:],
            })

        print(f"   Lote {b_idx + 1}/{total_batches} ({len(batch)} projetos)...")
        ai_results = call_gemini_batch(api_key, payload, period_label)

        for p in batch:
            fallback_obs, fallback_crit = build_deterministic_observation(p)
            res = ai_results.get(p["uid"], {})
            p["observacoes"] = res.get("observacoes") or fallback_obs
            p["motivo_critico_ia"] = res.get("motivo_critico") or fallback_crit

        # Pequena pausa entre lotes para respeitar RPM
        if b_idx + 1 < total_batches:
            time.sleep(1.5)


# ==============================================================================
# GERAÇÃO DA PLANILHA EXCEL (.XLSX) COM 2 ABAS
# ==============================================================================
def estimate_row_height(texts_and_widths: list[tuple[str, int]], min_height: float = 24.0) -> float:
    max_lines = 1
    for text, col_w in texts_and_widths:
        if not text:
            continue
        usable_w = max(10, col_w - 3)
        lines = 0
        for para in str(text).split("\n"):
            lines += max(1, math.ceil(len(para) / usable_w))
        if lines > max_lines:
            max_lines = lines
    return max(min_height, min(160.0, max_lines * 14.5 + 8))


def sort_projects(projects: list[dict]) -> list[dict]:
    def sort_key(p):
        # Prioridade executiva: Críticos -> Impedidos/Atrasados -> Em andamento -> Concluídos -> Cancelados
        if p["is_critico"] and not p["is_concluido"] and not p["is_cancelado"]:
            prio = 0
        elif (p["is_pausado"] or p["is_atrasado"]) and not p["is_concluido"] and not p["is_cancelado"]:
            prio = 1
        elif not p["is_concluido"] and not p["is_cancelado"]:
            prio = 2
        elif p["is_concluido"]:
            prio = 3
        else:
            prio = 4
        return (prio, normalize_text(p["projeto"]))

    return sorted(projects, key=sort_key)


def generate_excel(
    projects: list[dict],
    output_path: str,
    start_dt: datetime,
    end_dt: datetime,
    fonte_label: str,
) -> None:
    os.makedirs(os.path.dirname(output_path), exist_ok=True)
    wb = openpyxl.Workbook()

    # Paleta executiva TOTVS / Lexos
    NAVY = "0C2340"
    CYAN = "00A8E8"
    CRIT_HEADER = "8B1E0F"
    CRIT_SOFT = "FDECEA"
    WARN_SOFT = "FFF8E1"
    DONE_SOFT = "E8F5E9"
    ZEBRA = "F4F7FA"
    KPI_BG = "EBF3FA"
    BORDER_COLOR = "D0D7DE"

    thin = Side(border_style="thin", color=BORDER_COLOR)
    border_all = Border(left=thin, right=thin, top=thin, bottom=thin)

    font_title = Font(name="Calibri", size=14, bold=True, color="FFFFFF")
    font_sub = Font(name="Calibri", size=10, italic=True, color="E6EEF8")
    font_kpi_lbl = Font(name="Calibri", size=9, bold=True, color=NAVY)
    font_kpi_val = Font(name="Calibri", size=12, bold=True, color=NAVY)
    font_hdr = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
    font_cell = Font(name="Calibri", size=10, color="1F2328")
    font_cell_bold = Font(name="Calibri", size=10, bold=True, color="1F2328")
    font_crit_bold = Font(name="Calibri", size=10, bold=True, color=CRIT_HEADER)

    fill_navy = PatternFill("solid", fgColor=NAVY)
    fill_crit_hdr = PatternFill("solid", fgColor=CRIT_HEADER)
    fill_kpi = PatternFill("solid", fgColor=KPI_BG)
    fill_zebra = PatternFill("solid", fgColor=ZEBRA)
    fill_crit_row = PatternFill("solid", fgColor=CRIT_SOFT)
    fill_warn_row = PatternFill("solid", fgColor=WARN_SOFT)
    fill_done_row = PatternFill("solid", fgColor=DONE_SOFT)
    fill_white = PatternFill("solid", fgColor="FFFFFF")

    projects_sorted = sort_projects(projects)
    criticos = [p for p in projects_sorted if p["is_critico"]]
    total_ativos = len(projects_sorted)
    total_criticos = len(criticos)
    total_impedidos = sum(1 for p in projects_sorted if p["is_pausado"] and not p["is_concluido"] and not p["is_cancelado"])
    total_atrasados = sum(1 for p in projects_sorted if p["is_atrasado"])
    total_concluidos = sum(1 for p in projects_sorted if p["is_concluido"])

    period_str = f"{start_dt.strftime('%d/%m/%Y')} a {end_dt.strftime('%d/%m/%Y')}"
    gen_str = end_dt.strftime("%d/%m/%Y às %H:%M (BRT)")

    # ------------------------------------------------------------------
    # ABA 1: Status Geral
    # ------------------------------------------------------------------
    ws1 = wb.active
    ws1.title = "Status Geral"
    ws1.views.sheetView[0].showGridLines = True

    col_widths_1 = [38, 22, 26, 20, 22, 72]
    headers_1 = [
        "Projeto",
        "Produto",
        "Status",
        "Porcentagem de andamento do projeto",
        "Responsável",
        "Observações",
    ]

    # Banner título
    ws1.merge_cells("A1:F1")
    ws1["A1"] = "STATUS REPORT QUINZENAL — PROJETOS DE IMPLANTAÇÃO"
    ws1["A1"].font = font_title
    ws1["A1"].fill = fill_navy
    ws1["A1"].alignment = Alignment(horizontal="left", vertical="center", indent=1)
    ws1.row_dimensions[1].height = 30

    ws1.merge_cells("A2:F2")
    ws1["A2"] = f"Período analisado: {period_str}  |  Fonte: {fonte_label}  |  Gerado em: {gen_str}"
    ws1["A2"].font = font_sub
    ws1["A2"].fill = fill_navy
    ws1["A2"].alignment = Alignment(horizontal="left", vertical="center", indent=1)
    ws1.row_dimensions[2].height = 20

    # Barra de KPIs (linhas 4-5)
    kpis = [
        ("A", "Projetos Ativos no Período", total_ativos),
        ("B", "Projetos Críticos", total_criticos),
        ("C", "Impedidos / Pausados", total_impedidos),
        ("D", "Em Atraso", total_atrasados),
        ("E", "Concluídos no Período", total_concluidos),
        ("F", "Taxa Média de Andamento", sum(p["andamento"] for p in projects_sorted) / total_ativos if total_ativos else 0.0),
    ]
    ws1.row_dimensions[3].height = 8
    ws1.row_dimensions[4].height = 18
    ws1.row_dimensions[5].height = 24
    for col_letter, lbl, val in kpis:
        c_lbl = ws1[f"{col_letter}4"]
        c_val = ws1[f"{col_letter}5"]
        c_lbl.value = lbl
        c_lbl.font = font_kpi_lbl
        c_lbl.fill = fill_kpi
        c_lbl.alignment = Alignment(horizontal="center", vertical="center")
        c_lbl.border = border_all

        c_val.value = val
        c_val.font = font_crit_bold if (col_letter == "B" and total_criticos > 0) else font_kpi_val
        c_val.fill = fill_crit_row if (col_letter == "B" and total_criticos > 0) else fill_kpi
        c_val.alignment = Alignment(horizontal="center", vertical="center")
        c_val.border = border_all
        if col_letter == "F":
            c_val.number_format = "0.0%"

    ws1.row_dimensions[6].height = 10

    # Cabeçalho da tabela (linha 7)
    hdr_row_1 = 7
    ws1.row_dimensions[hdr_row_1].height = 28
    for idx, text in enumerate(headers_1, start=1):
        cell = ws1.cell(row=hdr_row_1, column=idx, value=text)
        cell.font = font_hdr
        cell.fill = fill_navy
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = border_all

    # Linhas de dados
    for row_idx, p in enumerate(projects_sorted, start=hdr_row_1 + 1):
        values = [
            p["projeto"],
            p["produto"],
            p["status_display"],
            p["andamento"],
            p["responsavel"],
            p.get("observacoes", ""),
        ]

        if p["is_critico"] and not p["is_concluido"] and not p["is_cancelado"]:
            row_fill = fill_crit_row
        elif p["is_concluido"]:
            row_fill = fill_done_row
        elif p["is_atrasado"] or p["is_pausado"]:
            row_fill = fill_warn_row
        else:
            row_fill = fill_zebra if row_idx % 2 == 0 else fill_white

        for col_idx, val in enumerate(values, start=1):
            c = ws1.cell(row=row_idx, column=col_idx, value=val)
            c.fill = row_fill
            c.border = border_all
            if col_idx == 1:
                c.font = font_crit_bold if p["is_critico"] else font_cell_bold
                c.alignment = Alignment(horizontal="left", vertical="top", wrap_text=True)
            elif col_idx in (2, 3, 5):
                c.font = font_cell
                c.alignment = Alignment(horizontal="center", vertical="top", wrap_text=True)
            elif col_idx == 4:
                c.font = font_cell_bold
                c.number_format = "0.0%"
                c.alignment = Alignment(horizontal="center", vertical="top")
            else:
                c.font = font_cell
                c.alignment = Alignment(horizontal="left", vertical="top", wrap_text=True)

        ws1.row_dimensions[row_idx].height = estimate_row_height(
            [(values[0], col_widths_1[0]), (values[2], col_widths_1[2]), (values[5], col_widths_1[5])]
        )

    for i, w in enumerate(col_widths_1, start=1):
        ws1.column_dimensions[get_column_letter(i)].width = w

    last_row_1 = max(hdr_row_1 + 1, hdr_row_1 + len(projects_sorted))
    ws1.auto_filter.ref = f"A{hdr_row_1}:F{last_row_1}"
    ws1.freeze_panes = f"A{hdr_row_1 + 1}"

    # ------------------------------------------------------------------
    # ABA 2: Projetos Críticos (Adendo)
    # ------------------------------------------------------------------
    ws2 = wb.create_sheet(title="Projetos Críticos")
    ws2.views.sheetView[0].showGridLines = True

    col_widths_2 = [38, 22, 26, 18, 22, 42, 62]
    headers_2 = [
        "Projeto",
        "Produto",
        "Status",
        "Porcentagem de andamento do projeto",
        "Responsável",
        "Motivo da Criticidade",
        "Observações (Evoluções, Impedimentos e Atrasos)",
    ]

    ws2.merge_cells("A1:G1")
    ws2["A1"] = "ADENDO — PROJETOS CRÍTICOS E MOTIVOS"
    ws2["A1"].font = font_title
    ws2["A1"].fill = fill_crit_hdr
    ws2["A1"].alignment = Alignment(horizontal="left", vertical="center", indent=1)
    ws2.row_dimensions[1].height = 30

    ws2.merge_cells("A2:G2")
    ws2["A2"] = f"Período analisado: {period_str}  |  Total de projetos críticos: {total_criticos}  |  Fonte: {fonte_label}"
    ws2["A2"].font = font_sub
    ws2["A2"].fill = fill_crit_hdr
    ws2["A2"].alignment = Alignment(horizontal="left", vertical="center", indent=1)
    ws2.row_dimensions[2].height = 20

    ws2.row_dimensions[3].height = 10

    hdr_row_2 = 4
    ws2.row_dimensions[hdr_row_2].height = 28
    for idx, text in enumerate(headers_2, start=1):
        cell = ws2.cell(row=hdr_row_2, column=idx, value=text)
        cell.font = font_hdr
        cell.fill = fill_crit_hdr
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = border_all

    if not criticos:
        ws2.merge_cells(f"A{hdr_row_2 + 1}:G{hdr_row_2 + 1}")
        c = ws2.cell(
            row=hdr_row_2 + 1,
            column=1,
            value="Nenhum projeto classificado como crítico dentro do período analisado.",
        )
        c.font = font_cell_bold
        c.alignment = Alignment(horizontal="center", vertical="center")
        ws2.row_dimensions[hdr_row_2 + 1].height = 28
    else:
        for row_idx, p in enumerate(criticos, start=hdr_row_2 + 1):
            # Combina campo estruturado + síntese da criticidade
            motivo_campo = p.get("motivo_criticidade", "").strip()
            motivo_ia = p.get("motivo_critico_ia", "").strip()
            if motivo_campo and motivo_ia and normalize_text(motivo_campo) not in normalize_text(motivo_ia):
                motivo_final = f"[{motivo_campo}] {motivo_ia}"
            else:
                motivo_final = motivo_ia or motivo_campo or "Não informado na plataforma."

            values = [
                p["projeto"],
                p["produto"],
                p["status_display"],
                p["andamento"],
                p["responsavel"],
                motivo_final,
                p.get("observacoes", ""),
            ]
            row_fill = fill_crit_row if row_idx % 2 == 1 else fill_white

            for col_idx, val in enumerate(values, start=1):
                c = ws2.cell(row=row_idx, column=col_idx, value=val)
                c.fill = row_fill
                c.border = border_all
                if col_idx == 1:
                    c.font = font_crit_bold
                    c.alignment = Alignment(horizontal="left", vertical="top", wrap_text=True)
                elif col_idx in (2, 3, 5):
                    c.font = font_cell
                    c.alignment = Alignment(horizontal="center", vertical="top", wrap_text=True)
                elif col_idx == 4:
                    c.font = font_cell_bold
                    c.number_format = "0.0%"
                    c.alignment = Alignment(horizontal="center", vertical="top")
                else:
                    c.font = font_cell
                    c.alignment = Alignment(horizontal="left", vertical="top", wrap_text=True)

            ws2.row_dimensions[row_idx].height = estimate_row_height([
                (values[0], col_widths_2[0]),
                (values[5], col_widths_2[5]),
                (values[6], col_widths_2[6]),
            ])

    for i, w in enumerate(col_widths_2, start=1):
        ws2.column_dimensions[get_column_letter(i)].width = w

    last_row_2 = max(hdr_row_2 + 1, hdr_row_2 + len(criticos))
    ws2.auto_filter.ref = f"A{hdr_row_2}:G{last_row_2}"
    ws2.freeze_panes = f"A{hdr_row_2 + 1}"

    wb.save(output_path)
    print(f"✅ Planilha salva com sucesso em: {output_path}")


# ==============================================================================
# GERENCIAMENTO DE ESTADO (1º RELATÓRIO vs A PARTIR DO 2º)
# ==============================================================================
def load_config() -> dict:
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {
        "relatorios_oficiais_gerados": 0,
        "proximo_incluir_jira": True,
        "ultimo_relatorio": None,
        "historico": [],
    }


def save_config(cfg: dict) -> None:
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2, ensure_ascii=False)


# ==============================================================================
# EXECUÇÃO PRINCIPAL
# ==============================================================================
def main():
    parser = argparse.ArgumentParser(
        description="Gera Status Report Quinzenal (Excel com 2 abas) na pasta Relatórios/"
    )
    parser.add_argument(
        "--fonte",
        choices=["auto", "ambos", "clickup", "jira"],
        default="auto",
        help="Fonte dos dados. Padrão 'auto': 1º relatório usa Jira (IL) + ClickUp (LEXOS); seguintes usam somente ClickUp.",
    )
    parser.add_argument(
        "--dias",
        type=int,
        default=15,
        help="Quantidade de dias do período analisado (padrão: 15).",
    )
    parser.add_argument(
        "--oficial",
        action="store_true",
        help="Marca como execução oficial (atualiza relatorio_quinzenal_config.json para que a partir do 2º use somente ClickUp).",
    )
    parser.add_argument(
        "--sem-ia",
        action="store_true",
        help="Gera observações estruturadas sem chamar a API do Gemini (útil para testes rápidos).",
    )
    parser.add_argument(
        "--saida",
        type=str,
        default="",
        help="Caminho personalizado do arquivo .xlsx de saída.",
    )
    args = parser.parse_args()

    now_brt = datetime.now(BRT)
    start_dt = (now_brt - timedelta(days=args.dias)).replace(hour=0, minute=0, second=0, microsecond=0)
    end_dt = now_brt
    period_label = f"{start_dt.strftime('%d/%m/%Y')} a {end_dt.strftime('%d/%m/%Y')}"

    cfg = load_config()
    if args.fonte == "auto":
        incluir_jira = bool(cfg.get("proximo_incluir_jira", True))
        incluir_clickup = True
    elif args.fonte == "ambos":
        incluir_jira, incluir_clickup = True, True
    elif args.fonte == "clickup":
        incluir_jira, incluir_clickup = False, True
    else:
        incluir_jira, incluir_clickup = True, False

    fontes = []
    if incluir_jira:
        fontes.append("Jira (IL)")
    if incluir_clickup:
        fontes.append("ClickUp (LEXOS)")
    fonte_label = " + ".join(fontes)

    print("=" * 68)
    print(f"📊 STATUS REPORT QUINZENAL — {now_brt.strftime('%d/%m/%Y %H:%M (BRT)')}")
    print(f"📅 Período analisado: {period_label} ({args.dias} dias)")
    print(f"🔌 Fonte(s): {fonte_label}")
    print("=" * 68)

    jira_projects = fetch_jira_il_projects(start_dt, end_dt) if incluir_jira else []
    cu_projects = fetch_clickup_lexos_projects(start_dt, end_dt) if incluir_clickup else []

    if incluir_jira and incluir_clickup:
        projects = merge_jira_and_clickup(jira_projects, cu_projects)
    else:
        projects = jira_projects + cu_projects

    print(f"📌 Total consolidado de projetos ativos no período: {len(projects)}")
    crit_count = sum(1 for p in projects if p["is_critico"])
    print(f"🚨 Projetos críticos identificados: {crit_count}")

    enrich_with_gemini(projects, period_label, use_ai=not args.sem_ia)

    os.makedirs(OUTPUT_DIR, exist_ok=True)
    if args.saida:
        output_path = args.saida
    else:
        fname = f"Status_Report_Quinzenal_{now_brt.strftime('%Y-%m-%d')}.xlsx"
        output_path = os.path.join(OUTPUT_DIR, fname)

    generate_excel(projects, output_path, start_dt, end_dt, fonte_label)

    if args.oficial:
        cfg["relatorios_oficiais_gerados"] = int(cfg.get("relatorios_oficiais_gerados", 0)) + 1
        cfg["proximo_incluir_jira"] = False
        cfg["ultimo_relatorio"] = now_brt.strftime("%Y-%m-%d %H:%M BRT")
        cfg.setdefault("historico", []).append({
            "data": now_brt.strftime("%Y-%m-%d"),
            "arquivo": os.path.relpath(output_path, ROOT_DIR).replace("\\", "/"),
            "fonte": fonte_label,
            "total_projetos": len(projects),
            "total_criticos": crit_count,
        })
        save_config(cfg)
        print("📝 Estado atualizado em relatorio_quinzenal_config.json (próximos relatórios usarão somente ClickUp LEXOS).")


if __name__ == "__main__":
    main()
