#!/usr/bin/env python3
"""
Monitor de licitações do PNCP -> Telegram
Segmento: soldagem, caldeiraria, pintura industrial, fabricação de
guarda-corpo, corrimão e esquadrias.

O que este script faz, em ordem:
  1. Lê as palavras-chave (categorias SERVICOS e MATERIAIS) e a lista
     de exclusão em palavras_chave.txt
  2. Consulta a API pública do PNCP (sem necessidade de login),
     endpoint de editais publicados (/v1/contratacoes/publicacao),
     a partir do último edital lido (ultima_varredura.json), e mantém
     só os que ainda recebem proposta
  3. Filtra as que batem com alguma palavra-chave positiva (serviço
     OU material) E não batem com nenhum termo de exclusão
  4. Classifica cada licitação como SERVIÇO ou MATERIAL: primeiro
     tenta usar o campo oficial dos itens (materialOuServico); se a
     consulta de itens falhar, cai para classificação por palavra-
     chave (qual lista bateu primeiro)
  5. Ignora as que já foram enviadas antes (guardadas em enviados.json)
  6. Envia cada licitação como uma mensagem separada no Telegram,
     organizadas em dois blocos -- 🔧 SERVIÇOS e 📦 MATERIAIS --
     mostrando órgão, UASG/número da compra, modalidade, encerramento
     e link de acesso
  7. Salva o registro do que já foi enviado

Sobre UASG: o PNCP não usa "UASG" como nome de campo, mas para órgãos
federais o campo unidadeOrgao.codigoUnidade É o código UASG (mesmo
código usado no Comprasnet/compras.gov.br). O número da compra vem no
campo numeroCompra. Órgãos estaduais/municipais não têm código UASG
-- por isso a mensagem mostra "UASG/Unidade" e cai para o código de
unidade genérico quando não é federal.
"""

import json
import os
import re
import time
import unicodedata
from datetime import datetime, timedelta
from pathlib import Path

import requests

# --------------------------------------------------------------------
# Configuração
# --------------------------------------------------------------------
BASE_URL = "https://pncp.gov.br/api/consulta"
# 6=Pregão Eletrônico, 4=Concorrência Eletrônica, 5=Concorrência Presencial,
# 7=Pregão Presencial, 8=Dispensa
MODALIDADES = [6, 4, 5, 7, 8]
# Primeira varredura (quando ainda não existe ultima_varredura.json):
DATA_INICIO_PADRAO = "2026-12-17T00:00:00"
TAMANHO_PAGINA = 50
MAX_PAGINAS = 1000         # trava de segurança por modalidade (a API só aceita 50 por página)

RAIZ = Path(__file__).resolve().parent.parent
ARQ_PALAVRAS = RAIZ / "palavras_chave.txt"
ARQ_ENVIADOS = RAIZ / "enviados.json"
# Guarda a data/hora de publicação do último edital lido. A próxima
# varredura começa dali (com sobreposição de segurança; repetidos são
# barrados pelo enviados.json).
ARQ_CONTROLE = RAIZ / "ultima_varredura.json"

TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")


# --------------------------------------------------------------------
# Utilidades de texto
# --------------------------------------------------------------------
def normalizar(texto: str) -> str:
    """minúsculas, sem acento, espaços colapsados -- pra comparar bem."""
    if not texto:
        return ""
    texto = texto.lower()
    texto = unicodedata.normalize("NFKD", texto).encode("ascii", "ignore").decode("ascii")
    texto = re.sub(r"\s+", " ", texto).strip()
    return texto


CNAE_POR_TERMO = {}  # termo normalizado -> rótulo do CNAE (linhas "@CNAE ...")


def carregar_palavras_chave():
    """Lê palavras_chave.txt e devolve (servicos, materiais, exclusao),
    cada uma como lista de termos já normalizados. Linhas começando com
    "@CNAE" definem o CNAE dos termos que vêm logo abaixo delas."""
    servicos, materiais, exclusao = [], [], []
    secao_atual = None
    cnae_atual = ""
    with open(ARQ_PALAVRAS, "r", encoding="utf-8") as f:
        for linha in f:
            linha = linha.strip()
            if not linha or linha.startswith("#"):
                continue
            if linha.startswith("@CNAE"):
                cnae_atual = linha[len("@CNAE"):].strip()
                continue
            if linha == "[SERVICOS]":
                secao_atual, cnae_atual = servicos, ""
                continue
            if linha == "[MATERIAIS]":
                secao_atual, cnae_atual = materiais, ""
                continue
            if linha == "[EXCLUSAO]":
                secao_atual, cnae_atual = exclusao, ""
                continue
            if secao_atual is not None:
                termo = normalizar(linha)
                if termo and termo not in secao_atual:
                    secao_atual.append(termo)
                    if cnae_atual and secao_atual is not exclusao:
                        CNAE_POR_TERMO.setdefault(termo, cnae_atual)
    return servicos, materiais, exclusao


def bate_com_alguma(texto_norm: str, termos: list) -> str | None:
    """Devolve o primeiro termo da lista que aparece no texto, ou None."""
    # O termo precisa começar no início de uma palavra: "cais" não bate
    # com "locais", mas "metal" continua batendo com "metalica".
    # Se vários termos baterem, fica o mais específico (o mais longo).
    melhor = None
    for termo in termos:
        if termo and re.search(r"(?<![a-z0-9])" + re.escape(termo), texto_norm):
            if melhor is None or len(termo) > len(melhor):
                melhor = termo
    return melhor


# --------------------------------------------------------------------
# Persistência simples (enviados.json)
# --------------------------------------------------------------------
def carregar_enviados() -> set:
    if not ARQ_ENVIADOS.exists():
        return set()
    try:
        with open(ARQ_ENVIADOS, "r", encoding="utf-8") as f:
            return set(json.load(f))
    except (json.JSONDecodeError, FileNotFoundError):
        return set()


def salvar_enviados(enviados: set):
    with open(ARQ_ENVIADOS, "w", encoding="utf-8") as f:
        json.dump(sorted(enviados), f, ensure_ascii=False, indent=2)


# --------------------------------------------------------------------
# Chamadas HTTP com retry / backoff
# --------------------------------------------------------------------
def requisitar_com_retry(url: str, params: dict, tentativas: int = 8):
    espera = 2
    for tentativa in range(1, tentativas + 1):
        try:
            resp = requests.get(url, params=params, headers={"accept": "*/*"}, timeout=30)
            if resp.status_code == 429:
                print(f"  Rate limit (429). Aguardando {espera}s... (tentativa {tentativa})")
                time.sleep(espera)
                espera = min(espera * 2, 60)
                continue
            if resp.status_code == 204:
                return {"data": [], "totalPaginas": 0}
            resp.raise_for_status()
            return resp.json()
        except requests.exceptions.RequestException as e:
            print(f"  Erro de rede ({e}). Aguardando {espera}s... (tentativa {tentativa})")
            time.sleep(espera)
            espera = min(espera * 2, 60)
    print(f"  Falhou após {tentativas} tentativas: {url}")
    return None


def carregar_controle() -> dict:
    if ARQ_CONTROLE.exists():
        try:
            return json.loads(ARQ_CONTROLE.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            pass
    return {}


def salvar_controle(dados: dict):
    ARQ_CONTROLE.write_text(json.dumps(dados, ensure_ascii=False, indent=2), encoding="utf-8")


def buscar_licitacoes_publicadas(data_inicial: str, data_final: str):
    """Consulta /v1/contratacoes/publicacao (editais publicados entre
    data_inicial e data_final, formato AAAAMMDD) para cada modalidade.
    Devolve (lista_bruta, paginas_com_falha)."""
    resultados = []
    paginas_com_falha = []
    for modalidade in MODALIDADES:
        pagina = 1
        total_paginas = None
        while pagina <= MAX_PAGINAS:
            params = {
                "dataInicial": data_inicial,
                "dataFinal": data_final,
                "codigoModalidadeContratacao": modalidade,
                "pagina": pagina,
                "tamanhoPagina": TAMANHO_PAGINA,
            }
            print(f"Consultando modalidade {modalidade}, página {pagina}/{total_paginas or '?'}...")
            dados = requisitar_com_retry(f"{BASE_URL}/v1/contratacoes/publicacao", params)
            if dados is None:
                # Página falhou mesmo após as tentativas: pula só esta página
                # (não abandona o restante da modalidade).
                paginas_com_falha.append((modalidade, pagina))
                if total_paginas is not None and pagina < total_paginas:
                    pagina += 1
                    time.sleep(5)
                    continue
                break
            lote = dados.get("data", [])
            if not lote:
                break
            resultados.extend(lote)
            total_paginas = dados.get("totalPaginas", 1)
            if pagina >= total_paginas:
                break
            pagina += 1
            time.sleep(0.4)  # não martelar a API
    if paginas_com_falha:
        print(f"ATENÇÃO: {len(paginas_com_falha)} página(s) não puderam ser lidas: {paginas_com_falha}")
    return resultados, paginas_com_falha


def proposta_ainda_aberta(item: dict, agora: datetime) -> bool:
    """Só interessa edital que ainda recebe proposta."""
    fim = item.get("dataEncerramentoProposta")
    if not fim:
        return False
    try:
        return datetime.fromisoformat(fim.replace("Z", "")) > agora
    except ValueError:
        return True


def classificar_material_ou_servico(item: dict) -> str | None:
    """Tenta confirmar via API de itens se a contratação é
    predominantemente MATERIAL ou SERVIÇO. Devolve 'M', 'S' ou None se
    não conseguir consultar (nesse caso o chamador usa fallback por
    palavra-chave)."""
    cnpj = item.get("orgaoEntidade", {}).get("cnpj")
    ano = item.get("anoCompra")
    sequencial = item.get("sequencialCompra")
    if not (cnpj and ano and sequencial):
        return None
    url = f"{BASE_URL}/v1/orgaos/{cnpj}/compras/{ano}/{sequencial}/itens"
    try:
        resp = requests.get(url, headers={"accept": "*/*"}, timeout=15)
        if resp.status_code != 200:
            return None
        itens = resp.json()
        if not itens:
            return None
        materiais = sum(1 for i in itens if i.get("materialOuServico") == "M")
        servicos = sum(1 for i in itens if i.get("materialOuServico") == "S")
        if materiais == 0 and servicos == 0:
            return None
        return "M" if materiais >= servicos else "S"
    except requests.exceptions.RequestException:
        return None


# --------------------------------------------------------------------
# UASG / número da compra / link / plataforma gratuita x paga
# --------------------------------------------------------------------
# Termos que identificam publicação pelo sistema oficial gratuito do
# Governo Federal (ComprasNet / compras.gov.br) -- não exige cadastro
# pago para participar.
TERMOS_PLATAFORMA_GRATUITA = [
    "comprasnet",
    "compras.gov",
    "comprasgov",
    "portal de compras do governo federal",
    "sistema de compras do governo federal",
]


def uasg_e_numero_compra(item: dict):
    """Para licitações do compras.gov.br, o código da unidade
    compradora do PNCP (unidadeOrgao.codigoUnidade) É o UASG (o PNCP
    reaproveita o mesmo cadastro do sistema federal SIASG/ComprasNet).
    O número da compra vem pronto no campo numeroCompra."""
    unidade = item.get("unidadeOrgao", {}) or {}
    codigo_unidade = unidade.get("codigoUnidade")
    numero_compra = item.get("numeroCompra")
    return codigo_unidade, numero_compra


def eh_plataforma_gratuita(item: dict) -> bool:
    """Considera gratuita (compras.gov.br / ComprasNet) quando o nome
    do sistema que publicou ou o link do sistema de origem menciona
    algum dos termos oficiais. Qualquer outro caso é tratado como
    plataforma que pode exigir cadastro pago (BLL, BNC, Licitanet,
    portais próprios de prefeituras, etc.)."""
    usuario = normalizar(item.get("usuarioNome", ""))
    link = normalizar(item.get("linkSistemaOrigem", "") or "")
    for termo in TERMOS_PLATAFORMA_GRATUITA:
        if termo in usuario or termo in link:
            return True
    return False


def montar_link(item: dict) -> str:
    """Sempre devolve um link utilizável -- nunca 'sem link direto'.
    Prioridade: 1) link direto do sistema de origem informado pelo
    PNCP; 2) link montado com cnpj/ano/sequencial (campos obrigatórios
    da API); 3) link montado a partir do numeroControlePNCP, caso os
    campos individuais venham vazios por alguma falha pontual da API."""
    link = item.get("linkSistemaOrigem")
    if link:
        return link

    cnpj = item.get("orgaoEntidade", {}).get("cnpj", "")
    ano = item.get("anoCompra", "")
    sequencial = item.get("sequencialCompra", "")
    if cnpj and ano and sequencial:
        return f"https://pncp.gov.br/app/editais/{cnpj}/{ano}/{sequencial}"

    numero_controle = item.get("numeroControlePNCP", "")
    m = re.match(r"^(\d{14})-\d-(\d{6})/(\d{4})$", numero_controle or "")
    if m:
        cnpj_extraido, sequencial_extraido, ano_extraido = m.groups()
        return f"https://pncp.gov.br/app/editais/{cnpj_extraido}/{ano_extraido}/{sequencial_extraido}"

    # último recurso: leva para a busca do PNCP pelo número de controle
    if numero_controle:
        return f"https://pncp.gov.br/app/busca?q={numero_controle}"
    return "https://pncp.gov.br/app/busca"


def formatar_valor(valor) -> str:
    if valor is None:
        return "não informado"
    try:
        valor = float(valor)
    except (TypeError, ValueError):
        return "não informado"
    if valor <= 0:
        return "não informado / sigiloso"
    texto = f"{valor:,.2f}"
    texto = texto.replace(",", "X").replace(".", ",").replace("X", ".")
    return f"R$ {texto}"


# --------------------------------------------------------------------
# Montagem das mensagens
# --------------------------------------------------------------------
def formatar_data(data_str: str) -> str:
    if not data_str:
        return "não informado"
    try:
        dt = datetime.fromisoformat(data_str.replace("Z", "+00:00"))
        return dt.strftime("%d/%m/%Y %H:%M")
    except ValueError:
        return data_str


def montar_mensagem_item(item: dict, categoria: str, termo_encontrado: str, gratuita: bool) -> str:
    orgao_info = item.get("orgaoEntidade", {}) or {}
    orgao = orgao_info.get("razaoSocial") or orgao_info.get("razaosocial") or "não informado"
    unidade = item.get("unidadeOrgao", {}).get("nomeUnidade", "")
    municipio = item.get("unidadeOrgao", {}).get("municipioNome", "")
    uf = item.get("unidadeOrgao", {}).get("ufSigla", "")
    modalidade = item.get("modalidadeNome", "não informado")
    objeto = item.get("objetoCompra", "não informado")
    encerramento = formatar_data(item.get("dataEncerramentoProposta"))
    valor_estimado = formatar_valor(item.get("valorTotalEstimado"))
    codigo_unidade, numero_compra = uasg_e_numero_compra(item)
    link = montar_link(item)

    icone = "🔧" if categoria == "S" else "📦"
    rotulo = "SERVIÇO" if categoria == "S" else "MATERIAL"
    selo_plataforma = "🟢 Plataforma gratuita (compras.gov.br)" if gratuita else "🔒 Outra plataforma (verificar exigência de cadastro)"

    linhas = [
        f"{icone} <b>{rotulo}</b> — {modalidade}",
        selo_plataforma,
        f"<b>Órgão:</b> {orgao}",
    ]
    if unidade:
        linhas.append(f"<b>Unidade:</b> {unidade}")
    if municipio or uf:
        linhas.append(f"<b>Local:</b> {municipio}/{uf}")
    if codigo_unidade:
        rotulo_uasg = "UASG" if gratuita else "Cód. Unidade"
        linhas.append(f"<b>{rotulo_uasg}:</b> {codigo_unidade}")
    if numero_compra:
        linhas.append(f"<b>Nº da Compra:</b> {numero_compra}")
    linhas.append(f"<b>Valor total estimado:</b> {valor_estimado}")
    linhas.append(f"<b>Encerramento das propostas:</b> {encerramento}")
    linhas.append(f"<b>Palavra-chave:</b> {termo_encontrado}")
    cnae = CNAE_POR_TERMO.get(termo_encontrado)
    if cnae:
        linhas.append(f"<b>CNAE relacionado:</b> {cnae}")
    linhas.append(f"<b>Objeto:</b> {objeto[:500]}")
    linhas.append(f"<b>Link:</b> {link}")
    return "\n".join(linhas)


# --------------------------------------------------------------------
# Telegram
# --------------------------------------------------------------------
def enviar_telegram(mensagem: str):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print("AVISO: TELEGRAM_BOT_TOKEN ou TELEGRAM_CHAT_ID não configurados.")
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": mensagem,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    tentativas = 4
    espera = 2
    for tentativa in range(1, tentativas + 1):
        try:
            resp = requests.post(url, json=payload, timeout=20)
            if resp.status_code == 200:
                return
            print(f"  Telegram respondeu {resp.status_code}: {resp.text[:200]}")
        except requests.exceptions.ReadTimeout:
            print(f"  Timeout no Telegram, tentando de novo... ({tentativa})")
        except requests.exceptions.RequestException as e:
            print(f"  Erro no Telegram: {e}")
        time.sleep(espera)
        espera *= 2


# --------------------------------------------------------------------
# Fluxo principal
# --------------------------------------------------------------------
def main():
    servicos_kw, materiais_kw, exclusao_kw = carregar_palavras_chave()
    enviados = carregar_enviados()

    # Horário de Brasília (o PNCP grava as datas em horário de Brasília)
    agora = datetime.utcnow() - timedelta(hours=3)
    controle = carregar_controle()
    data_manual = os.environ.get("DATA_INICIAL", "").strip()
    if re.fullmatch(r"\d{8}", data_manual):
        inicio = datetime.strptime(data_manual, "%Y%m%d")
        print(f"Data inicial informada manualmente: {inicio:%d/%m/%Y}")
    elif controle.get("ultima_publicacao"):
        inicio = datetime.fromisoformat(controle["ultima_publicacao"])
    else:
        inicio = datetime.fromisoformat(DATA_INICIO_PADRAO)

    if inicio > agora:
        print(f"Ponto de início ({inicio:%d/%m/%Y %H:%M}) ainda não chegou. Nada a fazer.")
        return

    data_inicial = inicio.strftime("%Y%m%d")
    data_final = agora.strftime("%Y%m%d")
    print(f"Buscando editais publicados no PNCP de {inicio:%d/%m/%Y %H:%M} até agora...")
    licitacoes, falhas = buscar_licitacoes_publicadas(data_inicial, data_final)
    print(f"Total bruto encontrado: {len(licitacoes)}")

    # Só editais publicados DEPOIS do ponto de parada (a API filtra por
    # dia; aqui filtramos pela hora exata de publicação).
    marco = inicio.strftime("%Y-%m-%dT%H:%M:%S")
    licitacoes = [i for i in licitacoes if (i.get("dataPublicacaoPncp") or "") > marco]
    print(f"Publicados depois de {inicio:%d/%m/%Y %H:%M}: {len(licitacoes)}")

    # Novo ponto de parada: publicação mais recente lida nesta varredura.
    # Só é gravado no FINAL, depois de enviar as mensagens.
    datas = [i.get("dataPublicacaoPncp") for i in licitacoes if i.get("dataPublicacaoPncp")]
    ultima_lida = max(datas) if datas else None

    def gravar_ponto_de_parada():
        if ultima_lida and not falhas:
            controle["ultima_publicacao"] = ultima_lida
        elif falhas:
            print("Houve páginas com falha: o ponto de parada não avança (próxima varredura repete o período).")
        controle["ultima_execucao"] = agora.strftime("%Y-%m-%dT%H:%M:%S")
        salvar_controle(controle)

    analisadas_abertas = 0

    # 4 grupos: serviço/material x gratuita/paga
    grupos = {
        ("S", True): [],
        ("S", False): [],
        ("M", True): [],
        ("M", False): [],
    }

    for item in licitacoes:
        numero_controle = item.get("numeroControlePNCP")
        if not numero_controle or numero_controle in enviados:
            continue
        if not proposta_ainda_aberta(item, agora):
            continue
        analisadas_abertas += 1

        texto_busca = normalizar(
            f"{item.get('objetoCompra', '')} {item.get('informacaoComplementar', '')}"
        )

        if bate_com_alguma(texto_busca, exclusao_kw):
            continue

        termo_servico = bate_com_alguma(texto_busca, servicos_kw)
        termo_material = bate_com_alguma(texto_busca, materiais_kw)

        if not termo_servico and not termo_material:
            continue

        # tenta confirmar via API de itens; se não conseguir, usa a
        # palavra-chave que bateu como critério (prioriza serviço,
        # que é o foco principal deste segmento)
        categoria_oficial = classificar_material_ou_servico(item)
        if categoria_oficial == "S" and termo_servico:
            categoria, termo = "S", termo_servico
        elif categoria_oficial == "M" and termo_material:
            categoria, termo = "M", termo_material
        elif termo_servico:
            categoria, termo = "S", termo_servico
        else:
            categoria, termo = "M", termo_material

        gratuita = eh_plataforma_gratuita(item)
        mensagem = montar_mensagem_item(item, categoria, termo, gratuita)
        grupos[(categoria, gratuita)].append((numero_controle, mensagem))

    total_novas = sum(len(v) for v in grupos.values())
    resumo = (
        f"🔎 <b>Varredura PNCP — CL Engenharia</b>\n"
        f"Publicados de {inicio:%d/%m/%Y %H:%M} até {agora:%d/%m/%Y %H:%M}\n"
        f"Editais lidos: {len(licitacoes)} | ainda abertos e não enviados: {analisadas_abertas}\n"
        f"Com aderência aos CNAEs: <b>{total_novas}</b>"
    )
    if falhas:
        resumo += f"\n⚠️ {len(falhas)} página(s) da API falharam; serão relidas na próxima varredura."
    enviar_telegram(resumo)
    if total_novas == 0:
        gravar_ponto_de_parada()
        print("Nada novo desta vez.")
        return

    print(
        "Novas licitações -- "
        f"Serviço/gratuita: {len(grupos[('S', True)])} | "
        f"Serviço/paga: {len(grupos[('S', False)])} | "
        f"Material/gratuita: {len(grupos[('M', True)])} | "
        f"Material/paga: {len(grupos[('M', False)])}"
    )

    titulos = {
        ("S", True): "🔧🟢 <b>SERVIÇO — Plataforma gratuita (compras.gov.br)</b>",
        ("S", False): "🔧🔒 <b>SERVIÇO — Outras plataformas</b>",
        ("M", True): "📦🟢 <b>MATERIAL — Plataforma gratuita (compras.gov.br)</b>",
        ("M", False): "📦🔒 <b>MATERIAL — Outras plataformas</b>",
    }

    # ordem de prioridade: serviço gratuito primeiro (foco do negócio +
    # sem custo de participação), depois material gratuito, depois as pagas
    for chave in [("S", True), ("M", True), ("S", False), ("M", False)]:
        itens_grupo = grupos[chave]
        if not itens_grupo:
            continue
        enviar_telegram(f"{titulos[chave]} — {len(itens_grupo)} nova(s)")
        for numero_controle, mensagem in itens_grupo:
            enviar_telegram(mensagem)
            enviados.add(numero_controle)
            salvar_enviados(enviados)  # salva a cada envio: se parar no meio, não repete
            time.sleep(1.5)

    salvar_enviados(enviados)
    gravar_ponto_de_parada()
    print("Concluído.")


if __name__ == "__main__":
    main()
