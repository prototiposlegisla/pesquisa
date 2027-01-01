import json
import os
import sys
import time
import hashlib
import argparse
import requests
import unicodedata
import re
from datetime import datetime, timedelta
from typing import List, Dict, Any, Optional, Tuple
from zoneinfo import ZoneInfo

# --- CONFIGURAÇÃO ---
BASE_URL = "https://splegisconsulta.saopaulo.sp.leg.br/Pesquisa/PageDataProjeto"
INDEX_URL = "https://splegisconsulta.saopaulo.sp.leg.br/Pesquisa/IndexProjeto"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Accept": "application/json, text/javascript, */*; q=0.01",
    "Referer": INDEX_URL,
    "X-Requested-With": "XMLHttpRequest",
    "Origin": "https://splegisconsulta.saopaulo.sp.leg.br",
}
MAX_RETRIES = 3
TIMEOUT_SECONDS = 180
PAGE_SIZE = 250  # servidor chegou a ~0,2s/registro em 08/10/2026 (~50s por página)
ANO_INICIO = 1991
DATA_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "dados", "projetos")
SP_TZ = ZoneInfo("America/Sao_Paulo")

# Tamanho de cada quinquênio (5 anos)
QUINQUENIO = 5

# Atualização leve (--delta): janela de datas de protocolo consultada, em dias,
# contando hoje. Dois dias cobrem a virada do dia e rodadas que não dispararam.
DELTA_DIAS = 2
# Uma janela de poucos dias traz dezenas de projetos. Muito acima disso, o
# servidor ignorou o filtro de data e está devolvendo a base inteira.
DELTA_MAX_PROJETOS = 500
ATUAL_FILENAME = "projetos-atual.json"
COLUMNS = ["tipo", "numero", "ano", "norma", "ementa", "promoventes", "palavras-chave", "searchable"]
# Colunas da tabela de resultados do SPLegis, na ordem em que a página as declara
# (a primeira, de ícones, não tem nome). Usadas para pedir ordenação explícita.
COLUNAS_DATATABLE = ["", "PROJETO", "EMENTA", "NORMA", "PALAVRA", "PROMOVENTE", "LOCALIZACAO"]

# --- UTILITÁRIOS ---

def ensure_data_dir():
    if not os.path.exists(DATA_DIR):
        os.makedirs(DATA_DIR)

def load_json(filename: str) -> Optional[Dict]:
    filepath = os.path.join(DATA_DIR, filename)
    if not os.path.exists(filepath):
        return None
    try:
        with open(filepath, 'r', encoding='utf-8') as f:
            return json.load(f)
    except Exception as e:
        print(f"  Erro ao ler {filename}: {e}")
        return None

def save_json(filename: str, data: Any):
    ensure_data_dir()
    filepath = os.path.join(DATA_DIR, filename)
    with open(filepath, 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False, separators=(',', ':'))
    print(f"  💾 Salvo: {filename}")

def content_hash(data: Any) -> str:
    """SHA256 do conteúdo JSON serializado (determinístico)."""
    raw = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()

def normalize_string(text: str) -> str:
    """
    Normaliza string para o campo searchable:
    1. Lowercase
    2. Remove acentos (NFD)
    3. Remove pontos de milhar em números
    4. Substitui underscore por espaço (SEM_PALAVRAS -> sem palavras)
    5. Remove pontuação restante (mantendo letras, números, espaços e pipe)
    6. Normaliza espaços
    """
    if not text:
        return ""

    # 1. Lowercase
    text = text.lower()

    # 2. Remover acentos (NFD)
    text = unicodedata.normalize('NFD', text).encode('ASCII', 'ignore').decode('utf-8')

    # 3. Remover pontos de milhar (pontos entre dígitos)
    text = re.sub(r'(?<=\d)\.(?=\d)', '', text)

    # 4. Substituir underscore por espaço
    text = text.replace('_', ' ')

    # 5. Remover pontuação restante (mantendo pipe, barra, hífen e parênteses)
    text = re.sub(r'[^a-z0-9\s|/\-\(\)]', '', text)

    # 6. Normalizar espaços
    text = re.sub(r'\s+', ' ', text).strip()

    return text

def normalize_searchable(components: List[str]) -> str:
    """
    Constrói o campo searchable final:
    1. Concatena com " | "
    2. Normaliza tudo
    3. Garante pipes sem espaços nas barreiras
    """

    # 1. Concatenar COM espaços (para evitar aglutinação na normalização)
    raw_text = " | ".join([c if c else "" for c in components])

    # 2. Normaliza
    normalized = normalize_string(raw_text)

    # 3. Garantir espaços ao redor de pipes
    # Ex: "pl | projeto" -> " pl | projeto | "
    # Primeiro substitui pipes por " | "
    final_text = re.sub(r'\s*\|\s*', ' | ', normalized)

    # 4. Adicionar espaços no início e fim
    final_text = f" {final_text} "

    return final_text

# --- EXTRAÇÃO E TRANSFORMAÇÃO ---

def _abrir_sessao() -> Tuple[requests.Session, str]:
    """
    Abre uma sessão na página de pesquisa e extrai o antiforgery token.

    O endpoint PageDataProjeto passou a exigir POST autenticado por
    __RequestVerificationToken (cookie + campo do formulário). Requisições GET
    sem token são redirecionadas (302) para /Error/HttpError, que devolve HTML.
    """
    session = requests.Session()
    session.headers.update(HEADERS)

    resp = session.get(INDEX_URL, timeout=60)
    resp.raise_for_status()

    match = re.search(
        r'name="__RequestVerificationToken"[^>]*value="([^"]+)"',
        resp.text
    )
    if not match:
        raise Exception("__RequestVerificationToken não encontrado na página de pesquisa")

    return session, match.group(1)

def _parametros_ordenacao() -> Dict[str, Any]:
    """
    Parâmetros do DataTables que pedem ordenação pela coluna PROJETO (ano, número, tipo).

    Sem eles o servidor não garante a mesma ordem entre uma página e outra: páginas
    se sobrepõem, projetos ficam de fora e a coleta do quinquênio falha por
    "Paginação inconsistente". A chave ano+número+tipo é única, então a ordem é total.
    """
    params: Dict[str, Any] = {}
    for i, nome in enumerate(COLUNAS_DATATABLE):
        params[f"columns[{i}][data]"] = i
        params[f"columns[{i}][name]"] = nome
        params[f"columns[{i}][searchable]"] = "true"
        params[f"columns[{i}][orderable]"] = "true" if nome and nome != "PALAVRA" else "false"
        params[f"columns[{i}][search][value]"] = ""
        params[f"columns[{i}][search][regex]"] = "false"
    params["order[0][column]"] = COLUNAS_DATATABLE.index("PROJETO")
    params["order[0][dir]"] = "asc"
    params["search[value]"] = ""
    params["search[regex]"] = "false"
    return params

def _fetch_page(filtros: Dict[str, Any], start: int, descricao: str,
                permite_vazio: bool = False) -> Tuple[List[Dict], int]:
    """
    Busca uma página de PAGE_SIZE projetos, com retries.
    Retorna (itens, recordsFiltered).

    filtros: campos do formulário de pesquisa (anoInicio/anoFim, autuacaoI/autuacaoF...).
    permite_vazio: aceita resultado sem itens (janela de datas sem protocolo).
    """
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            # Sessão + token são renovados a cada tentativa (o token é de uso único
            # por sessão e expira; reaproveitar após falha só repetiria o erro).
            session, token = _abrir_sessao()

            payload = {
                **_parametros_ordenacao(),
                **filtros,
                "length": PAGE_SIZE,
                "tipo": 0,
                "start": start,
                "draw": 1,
                # Sem filtroclicado=1 o servidor responde 200 com recordsFiltered=0.
                "filtroclicado": 1,
                "__RequestVerificationToken": token,
            }

            response = session.post(BASE_URL, data=payload, timeout=TIMEOUT_SECONDS)

            if response.status_code == 200:
                try:
                    data = response.json()
                except ValueError:
                    print(f"  ❌ Erro: resposta não é JSON. Content-Type: {response.headers.get('Content-Type')}. URL final: {response.url}. Len: {len(response.content)}")
                    data = None

                if data is not None:
                    filtered = data.get("recordsFiltered", 0)
                    total = data.get("recordsTotal", 0)
                    items = data.get("data", [])
                    if items or total == 0 or (permite_vazio and filtered == 0):
                        return items, filtered
                    # Base tem registros mas o filtro não retornou nada: sinal de
                    # parâmetro rejeitado silenciosamente, não de período vazio.
                    print(f"  ❌ Resposta vazia inesperada: recordsTotal={total}, recordsFiltered={filtered}")
            else:
                print(f"  ❌ Erro HTTP {response.status_code}")

        except Exception as e:
            print(f"  ❌ Exceção: {e}")

        if attempt < MAX_RETRIES:
            wait_time = 15 * (2 ** (attempt - 1))
            print(f"  ⏳ Aguardando {wait_time}s (tentativa {attempt + 1}/{MAX_RETRIES})...")
            time.sleep(wait_time)

    print(f"  🚨 Falha definitiva ao buscar {descricao} (start={start})")
    raise Exception(f"Falha ao buscar dados de {descricao}")

def _fetch_all(filtros: Dict[str, Any], descricao: str, permite_vazio: bool = False,
               max_projetos: Optional[int] = None) -> List[Dict]:
    """
    Busca todos os projetos que atendem aos filtros, paginando de PAGE_SIZE em PAGE_SIZE.

    O tempo de resposta do servidor cresce com o número de registros pedidos;
    pedir um quinquênio inteiro de uma vez (length=0) passou a estourar o timeout.
    """
    print(f"  🔄 Buscando {descricao} (páginas de {PAGE_SIZE})...")

    items, filtered = _fetch_page(filtros, 0, descricao, permite_vazio)
    if max_projetos is not None and filtered > max_projetos:
        raise Exception(f"Servidor informa {filtered} projetos para {descricao} (limite esperado: {max_projetos}); filtro provavelmente ignorado")
    por_codigo = {p.get("codigo"): p for p in items}

    start = PAGE_SIZE
    while start < filtered:
        print(f"     {start}/{filtered}...")
        page, _ = _fetch_page(filtros, start, descricao)
        por_codigo.update((p.get("codigo"), p) for p in page)
        start += PAGE_SIZE

    # Ordenação instável no servidor faria páginas se sobreporem e outras ficarem
    # de fora; a contagem de códigos únicos denuncia isso.
    projetos = list(por_codigo.values())
    if len(projetos) != filtered:
        raise Exception(f"Paginação inconsistente em {descricao}: {len(projetos)} projetos únicos, servidor informa {filtered}")

    print(f"  ✅ {len(projetos)} projetos (Total: {filtered})")
    return projetos

def fetch_projects(ano_inicio: int, ano_fim: int, permite_vazio: bool = False) -> List[Dict]:
    """Busca todos os projetos apresentados entre os anos dados."""
    return _fetch_all({"anoInicio": ano_inicio, "anoFim": ano_fim}, f"{ano_inicio}-{ano_fim}", permite_vazio)

def fetch_projects_por_protocolo(data_inicio: datetime, data_fim: datetime) -> List[Dict]:
    """Busca os projetos protocolados entre as datas dadas (inclusive). Pode ser vazio."""
    ini, fim = data_inicio.strftime("%d/%m/%Y"), data_fim.strftime("%d/%m/%Y")
    return _fetch_all(
        {"autuacaoI": ini, "autuacaoF": fim},
        f"protocolo de {ini} a {fim}",
        permite_vazio=True,
        max_projetos=DELTA_MAX_PROJETOS,
    )

def transform_norma(norma: Dict) -> str:
    """Input: {'numero': 18349, 'ano': 2025} -> Output: '18349/2025'"""
    if norma and norma.get("numero"):
        return f"{norma['numero']}/{norma['ano']}"
    return ""

def transform_promoventes(promoventes: List[Dict]) -> str:
    """Output: 'ELISEU | Mesa Diretora'"""
    result = []
    if not promoventes:
        return ""

    for p in promoventes:
        texto = p.get("texto", "").strip()

        # Regra Mesa Diretora
        if texto.upper().startswith("MESA"):
            result.append("Mesa Diretora")
            continue

        # Regra Vereador
        if texto.startswith("Ver. "):
            texto = texto.replace("Ver. ", "")

        result.append(texto)

    return " | ".join(result)

def transform_assuntos(assuntos: List[Dict]) -> str:
    """Output: 'A | B' or 'SEM_PALAVRAS'"""
    if not assuntos:
        return "SEM_PALAVRAS"

    palavras = [a.get("texto", "").strip() for a in assuntos]
    return " | ".join(palavras)

def transform_project(proj: Dict) -> List[str]:
    try:
        tipo = proj.get("sigla", "")
        numero = str(proj.get("numero", ""))
        ano = str(proj.get("ano", ""))
        ementa = proj.get("ementa", "")

        norma = transform_norma(proj.get("norma"))
        promoventes = transform_promoventes(proj.get("promoventes"))
        keywords = transform_assuntos(proj.get("assuntos"))

        tipo_map = {
            "PL": "Projeto de Lei",
            "PDL": "Projeto de Decreto Legislativo",
            "PR": "Projeto de Resolução",
            "PLO": "Projeto de Lei Orgânica"
        }
        tipo_extenso = tipo_map.get(tipo, "")

        search_components = [
            tipo,
            tipo_extenso,
            numero,
            ano,
            norma,
            ementa,
            keywords,
            promoventes,
            f"{numero}/{ano}"
        ]
        searchable = normalize_searchable(search_components)

        return [
            tipo,
            numero,
            ano,
            norma,
            ementa,
            promoventes,
            keywords,
            searchable
        ]
    except Exception as e:
        print(f"Erro ao transformar projeto {proj.get('codigo')}: {e}")
        return None

# --- PROCESSAMENTO ---

def _ano_pode_estar_vazio(ano_inicio: int, ano_fim: int, filename: str) -> bool:
    """
    Nos primeiros dias de janeiro o ano corrente ainda não tem projetos, e a
    resposta vazia é legítima. Deixa de ser aceita assim que a base gravada tiver
    algum projeto do ano: daí em diante, vazio é falha do servidor e não pode
    apagar a camada.
    """
    ano_corrente = datetime.now(SP_TZ).year
    if not (ano_inicio == ano_fim == ano_corrente):
        return False
    gravada = load_json(filename) or {}
    return not any(row[2] == str(ano_corrente) for row in gravada.get("data", []))

def process_layer(ano_inicio: int, ano_fim: int, output_filename: str,
                  existing_hashes: Dict[str, str]) -> Tuple[bool, int, Optional[str]]:
    """
    Busca, transforma e salva uma layer, verificando hash para evitar gravações desnecessárias.
    Retorna (success, count, new_hash).
    """
    print(f"\n  📦 {output_filename} ({ano_inicio}-{ano_fim})")

    try:
        raw_projects = fetch_projects(
            ano_inicio, ano_fim,
            permite_vazio=_ano_pode_estar_vazio(ano_inicio, ano_fim, output_filename),
        )
        raw_projects.sort(key=lambda x: x.get("codigo", 0), reverse=True)

        processed_data = []
        for proj in raw_projects:
            row = transform_project(proj)
            if row:
                processed_data.append(row)

        final_json = {
            "columns": COLUMNS,
            "data": processed_data
        }

        # Hash check
        new_hash = content_hash(final_json)
        old_hash = existing_hashes.get(output_filename)

        if new_hash == old_hash:
            print(f"  ⏭️  sem mudanças ({len(processed_data)} projetos, hash={new_hash[:12]}...)")
            return True, len(processed_data), new_hash

        # Validar antes de salvar
        if validate_data(raw_projects, final_json):
            save_json(output_filename, final_json)
            print(f"     → {len(processed_data)} projetos, hash={new_hash[:12]}...")
            return True, len(processed_data), new_hash
        else:
            print(f"  ❌ Validação falhou para {output_filename}. Arquivo não salvo.")
            return False, 0, None

    except Exception as e:
        print(f"  ❌ Falha crítica processando camada: {e}")
        return False, 0, None

# --- ATUALIZAÇÃO LEVE (DELTA) ---

def _github_output(chave: str, valor: str):
    """Expõe um resultado para os passos seguintes do workflow (no-op fora do Actions)."""
    caminho = os.environ.get("GITHUB_OUTPUT")
    if caminho:
        with open(caminho, "a", encoding="utf-8") as f:
            f.write(f"{chave}={valor}\n")

def process_delta() -> bool:
    """
    Acrescenta à camada do ano corrente os projetos protocolados nos últimos
    DELTA_DIAS dias, sem refazer a camada: uma única consulta pequena ao servidor.

    Só enxerga projetos novos ou os da própria janela; alterações em projetos
    antigos (norma, coautoria, palavras-chave) ficam para a reconstrução diária.

    Retorna True se a camada foi alterada e gravada.
    """
    agora = datetime.now(SP_TZ)
    ano_corrente = agora.year
    print(f"⚡ Atualização leve de projetos — {agora.strftime('%d/%m/%Y %H:%M')}")

    version = load_json("version.json")
    atual = load_json(ATUAL_FILENAME)
    camada = (version or {}).get("camadas", {}).get("projetos-atual")
    if not version or not atual or not camada:
        raise Exception("Base existente não encontrada (version.json / projetos-atual.json); rode a atualização completa antes")
    if atual.get("columns") != COLUMNS:
        raise Exception("projetos-atual.json com colunas diferentes das esperadas")

    # Na virada do ano a camada "atual" ainda é a do ano anterior até a
    # reconstrução completa redefinir as camadas; o delta não mexe nisso.
    if version.get("anoCorrente") != ano_corrente:
        print(f"  ⏭️  Base ainda no ano {version.get('anoCorrente')}; aguardando a reconstrução completa.")
        return False

    raw = fetch_projects_por_protocolo(agora - timedelta(days=DELTA_DIAS - 1), agora)
    raw = [p for p in raw if p.get("ano") == ano_corrente]
    # Mais recente primeiro, como na camada completa
    raw.sort(key=lambda x: x.get("codigo", 0), reverse=True)

    linhas = []
    for proj in raw:
        row = transform_project(proj)
        if row is None:
            raise Exception(f"Projeto {proj.get('codigo')} não pôde ser transformado")
        linhas.append(row)

    if not linhas:
        print("  ⏭️  Nenhum projeto protocolado na janela.")
        return False

    if not validate_data(raw, {"columns": COLUMNS, "data": linhas}):
        raise Exception("Validação falhou para os projetos da janela")

    chave = lambda row: (row[0], row[1], row[2])  # tipo, numero, ano
    posicao = {chave(row): i for i, row in enumerate(atual["data"])}
    novos, alterados = [], 0
    for row in linhas:
        i = posicao.get(chave(row))
        if i is None:
            novos.append(row)
        elif atual["data"][i] != row:
            atual["data"][i] = row
            alterados += 1

    if not novos and not alterados:
        print(f"  ⏭️  sem mudanças ({len(linhas)} projetos na janela, todos já na base)")
        return False

    atual["data"] = novos + atual["data"]
    for row in novos:
        print(f"  ➕ {row[0]} {row[1]}/{row[2]}")
    print(f"  → {len(novos)} novo(s), {alterados} alterado(s)")

    save_json(ATUAL_FILENAME, atual)
    camada["projetos"] = len(atual["data"])
    camada["hash"] = content_hash(atual)
    version["lastUpdate"] = agora.isoformat()
    version["totalProjetos"] = sum(info.get("projetos", 0) for info in version["camadas"].values())
    save_json("version.json", version)
    return True

# --- VALIDAÇÃO ---

def validate_data(original: List[Dict], processed: Dict) -> bool:
    print("  🔍 Validando...")

    if "columns" not in processed or "data" not in processed: return False

    ano_corrente = datetime.now(SP_TZ).year

    for i, row in enumerate(processed["data"]):
        tipo, numero, ano, norma, ementa, promoventes, keywords, searchable = row

        if tipo not in ["PL", "PDL", "PR", "PLO"]: return False
        if not numero.isdigit(): return False
        if not (ANO_INICIO <= int(ano) <= ano_corrente + 1): return False
        if norma and "/" not in norma: return False

        if not keywords: return False

        if "Ver. " in promoventes:
            print(f"  ❌ FALHA: 'Ver.' encontrado em {promoventes}")
            return False
        if "MESA DA CAMARA" in promoventes.upper():
             print(f"  ❌ FALHA: Mesa não simplificada: {promoventes}")
             return False

        if any(c in searchable for c in "áéíóúãõç_"): return False
        if "|" not in searchable: return False

    if len(original) != len(processed["data"]): return False

    print("  ✅ Validação OK")
    return True

# --- DEFINIÇÃO DE LAYERS ---

def build_layers(ano_corrente: int) -> List[Dict]:
    """
    Constrói a lista de layers a processar.
    - Layer "atual": ano corrente
    - Layer do quinquênio corrente (dinâmica): do início do quinquênio até ano_corrente-1
    - Layers completas de quinquênios passados (geradas dinamicamente)

    Quinquênios: 1991-1995, 1996-2000, 2001-2005, ..., 2026-2030, ...
    """
    layers = []

    # 1. Layer atual (ano corrente)
    layers.append({
        "name": "projetos-atual.json",
        "start": ano_corrente,
        "end": ano_corrente,
        "key": "projetos-atual",
    })

    # 2. Gerar todos os quinquênios de ANO_INICIO até ano_corrente-1
    # Início do quinquênio do ano corrente
    quinq_corrente_start = ((ano_corrente - ANO_INICIO) // QUINQUENIO) * QUINQUENIO + ANO_INICIO

    # Layer do quinquênio corrente (parcial: de quinq_start até ano_corrente-1)
    quinq_end = ano_corrente - 1
    if quinq_end >= quinq_corrente_start:
        if quinq_corrente_start == quinq_end:
            name = f"projetos-{quinq_corrente_start}.json"
        else:
            name = f"projetos-{quinq_corrente_start}-{quinq_end}.json"

        layers.append({
            "name": name,
            "start": quinq_corrente_start,
            "end": quinq_end,
            "key": name.replace(".json", ""),
        })

    # 3. Layers de quinquênios completos (passados)
    q_start = ANO_INICIO
    while q_start + QUINQUENIO - 1 < quinq_corrente_start:
        q_end = q_start + QUINQUENIO - 1
        name = f"projetos-{q_start}-{q_end}.json"
        layers.append({
            "name": name,
            "start": q_start,
            "end": q_end,
            "key": name.replace(".json", ""),
        })
        q_start += QUINQUENIO

    return layers

# --- FLUXO PRINCIPAL ---

def main():
    sys.stdout.reconfigure(encoding='utf-8')

    parser = argparse.ArgumentParser(description="Atualiza base de projetos legislativos de São Paulo")
    parser.add_argument('--layer', type=str, default='all',
                        help='Layers a processar: all, atual, ou nomes separados por vírgula')
    parser.add_argument('--delta', action='store_true',
                        help='Atualização leve: só acrescenta os projetos protocolados nos últimos dias')
    args = parser.parse_args()

    if args.delta:
        try:
            changed = process_delta()
        except Exception as e:
            print(f"  ❌ Falha na atualização leve: {e}")
            sys.exit(1)
        _github_output("changed", "true" if changed else "false")
        return

    ano_corrente = datetime.now(SP_TZ).year
    all_layers = build_layers(ano_corrente)

    print(f"📋 Atualização de Projetos Legislativos — {datetime.now(SP_TZ).strftime('%d/%m/%Y %H:%M')}")
    print(f"   Ano corrente: {ano_corrente}")
    print(f"   Layers disponíveis: {len(all_layers)}")
    for l in all_layers:
        print(f"     {l['name']} ({l['start']}-{l['end']})")
    print()

    # Determinar quais layers processar
    requested = args.layer.strip()
    if requested == 'all':
        selected_layers = all_layers
    else:
        parts = [p.strip() for p in requested.split(',')]
        selected_layers = []
        layer_by_key = {l["key"]: l for l in all_layers}
        # Também mapear por "atual" como alias
        layer_by_alias = {"atual": "projetos-atual"}

        for p in parts:
            key = layer_by_alias.get(p, p)
            # Tentar match direto
            if key in layer_by_key:
                selected_layers.append(layer_by_key[key])
            else:
                # Tentar como prefixo: "projetos-2021-2025" ou "2021-2025" ou "2021"
                candidate = f"projetos-{p}" if not p.startswith("projetos-") else p
                if candidate in layer_by_key:
                    selected_layers.append(layer_by_key[candidate])
                else:
                    # Buscar por match parcial
                    found = False
                    for l in all_layers:
                        if p in l["key"] or p in l["name"]:
                            selected_layers.append(l)
                            found = True
                            break
                    if not found:
                        print(f"  ⚠️ Layer desconhecida: {p}")

    if not selected_layers:
        print("Nenhuma layer selecionada!")
        sys.exit(1)

    # Carregar version.json existente e extrair hashes
    existing_version = load_json("version.json") or {}
    existing_hashes = {}
    for key, info in existing_version.get("camadas", {}).items():
        if "hash" in info:
            existing_hashes[info.get("arquivo", "").replace("dados/projetos/", "")] = info["hash"]

    # Processar layers
    print(f"⚙️  Processando {len(selected_layers)} layer(s)")

    version_info = {
        "lastUpdate": datetime.now(SP_TZ).isoformat(),
        "anoCorrente": ano_corrente,
        "camadas": existing_version.get("camadas", {}),
    }

    has_error = False
    layers_changed = 0

    for i, layer in enumerate(selected_layers):
        success, count, new_hash = process_layer(
            layer["start"], layer["end"], layer["name"], existing_hashes
        )

        if success and new_hash:
            version_info["camadas"][layer["key"]] = {
                "arquivo": f"dados/projetos/{layer['name']}",
                "anos": f"{layer['start']}-{layer['end']}" if layer['start'] != layer['end'] else str(layer['start']),
                "projetos": count,
                "hash": new_hash,
            }
            # Detectar se houve mudança real
            if existing_hashes.get(layer["name"]) != new_hash:
                layers_changed += 1
        elif not success:
            has_error = True
            print(f"  ⚠️ Erro ao processar: {layer['name']}")

        if i < len(selected_layers) - 1:
            time.sleep(15)

    # Remover layers antigas que não existem mais na nova estrutura
    valid_keys = {l["key"] for l in all_layers}
    old_keys = [k for k in version_info["camadas"] if k not in valid_keys]
    for k in old_keys:
        del version_info["camadas"][k]

    # Ordenar camadas por ano DESC (mais recente primeiro) para manter cronologia
    camadas_ordenadas = dict(sorted(
        version_info["camadas"].items(),
        key=lambda item: int(item[1]["anos"].split("-")[-1]),
        reverse=True
    ))
    version_info["camadas"] = camadas_ordenadas

    # Calcular total
    version_info["totalProjetos"] = sum(
        info.get("projetos", 0) for info in version_info["camadas"].values()
    )

    save_json("version.json", version_info)

    # Resumo
    total = version_info["totalProjetos"]
    print(f"\n🏁 Concluído!")
    print(f"   Total: {total} projetos em {len(version_info['camadas'])} layers")
    print(f"   Layers atualizadas: {layers_changed}")

    if has_error:
        print("   ⚠️ Houve erros durante o processamento.")
        sys.exit(1)

if __name__ == "__main__":
    main()
