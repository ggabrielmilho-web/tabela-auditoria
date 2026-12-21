# -*- coding: utf-8 -*-
"""COMPROVANTES DE ENTREGA — o saldo do CTRB só sai com o comprovante de todos os CT-e (17/11/2026).

Pedido do usuário: o saldo do agregado/terceiro sai às quintas e depende de o comprovante de entrega estar no
SSW. Hoje alguém confere à mão; o objetivo é liberar (ou segurar) o saldo sozinho. Vai em etapas:

  1. (esta) a REGRA de cada cliente e a tela: o que cada saldo vai exigir e a situação de cada CT-e;
  2. o robô no servidor do SSW lê, por CTRB, se cada CT-e tem comprovante (073 → 023 → 101) e manda a imagem;
  3. a imagem é lida às cegas (Claude, em lote, de noite) e comparada no código com o CT-e e a NF;
  4. a liberação do saldo pela regra.

A regra é do CLIENTE (o tomador/pagador do CT-e), não do CTRB: um CTRB leva CT-e de vários clientes. O cliente
é o mesmo do Faturamento — a raiz do CNPJ (8 dígitos), com os grupos econômicos juntos (`GRUPOS_ECONOMICOS` do
server.py, passado aqui como `grupos`). Decisão do usuário em 17/11/2026: todo cliente entra exigindo o canhoto
da NF + o DACTE assinado; só o Martins não exige. Cliente novo é criado sozinho com a regra padrão, na primeira
vez que aparece num CTRB, e o financeiro muda se precisar (com histórico de quem e quando).

Puro onde dá: `painel`/`situacao` recebem o que foi lido e devolvem o que a tela mostra.
"""
import base64
import io
import json
import hashlib
import hmac
import os
import re
import unicodedata
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone

import calendario_pag as cal

EXIGE = {
    'nf_cte': 'Canhoto da NF + DACTE',
    'nf': 'Só o canhoto da NF',
    'cte': 'Só o DACTE assinado/carimbado',     # 07/12/2026: decisão da diretoria (§13 #1)
    'form_nf': 'Formulário de entrega do cliente, um por NF',   # 07/12/2026: §13 #6 — canhoto e DACTE não valem
    'nf_ou_cte': 'Canhoto da NF ou o DACTE assinado',          # 08/12/2026: planilha COMPROVANTES ("canhotos OU CT-e")
    'nenhum': 'Não exige',
}
PADRAO = 'nf_cte'
# Martins (raiz principal do grupo; a outra raiz cai nesta pelo GRUPOS_ECONOMICOS) — decisão do usuário, 17/11/2026
SEMENTE = {'18485037': ('nenhum', 'Não precisa de comprovante (definido na implantação).')}
SEM_ENTREGA = {'COMPLEMENTAR FRETE'}          # complemento de frete não tem entrega própria

# Viagem quebrada no hub (decisão do usuário, 03/12/2026): o CTRB de AGREGADO que termina em Uberlândia, com o CT-e
# entregando em OUTRA cidade, é a 1ª perna — não entrega nada, então não precisa de comprovante e o saldo pode sair.
# Não espera o CTRB da perna seguinte: a carga às vezes fica no armazém e o motorista não pode ser prejudicado.
# Quem entrega (o destino do CTRB é a cidade de entrega do CT-e, inclusive Uberlândia) continua exigindo. Só
# Uberlândia "por enquanto"; só agregado (terceiro/carreteiro segue a regra do cliente). As outras travas (casos
# abertos no Pagamentos CTRB) continuam valendo — "precisa realizar a tratativa independente da situação".
HUBS_1A_PERNA = ('UBERLANDIA/MG',)
TIPOS_1A_PERNA = ('AGREGADO',)
# Regra dos 7 dias (decisão do usuário, 03/12/2026, vale para TODO saldo): o saldo só pode sair na 1ª quinta que
# esteja a pelo menos 7 dias da emissão do CTRB. Emitido qui 03/12 → qui 10/12; emitido sex 04/12 → qui 17/12.
DIAS_MIN_SALDO = 7
QUINTA = 3                                     # date.weekday() da quinta

# situação de cada CT-e: (nível do sinal, texto)
STATUS = {
    'sem_comprovante': ('vermelho', 'Entregue no SSW, sem comprovante'),
    'nao_entregue': ('vermelho', 'Não entregue no SSW'),
    'erro_leitura': ('cinza', 'O robô não conseguiu ler no SSW'),
    'divergente': ('amarelo', 'O comprovante não bate com o CT-e'),
    'canhoto_pendente': ('amarelo', 'Canhoto da NF pendente'),
    'ilegivel': ('amarelo', 'Imagem ilegível — conferir à mão'),
    'ok_ressalva': ('amarelo', 'Comprovante provável, com ressalva — conferir à mão'),
    'sem_leitura': ('cinza', 'Ainda não lido no SSW'),
    'aguardando_ia': ('cinza', 'Comprovante no SSW — falta conferir a imagem'),
    'baixa_app': ('vermelho', 'Baixado pelo app do motorista — falta o físico'),
    'autor_fora': ('amarelo', 'Comprovante lançado por usuário fora da lista'),
    'sem_autor': ('amarelo', 'Não achei nas ocorrências quem lançou o comprovante'),
    'sem_ocorrencias': ('cinza', 'Falta ler as ocorrências (quem lançou o comprovante)'),
    'ok': ('verde', 'Comprovante conferido'),
    'ok_manifesto': ('verde', 'Manifesto assinado pelo operador logístico'),
    'ok_manifesto_sem_baixa': ('verde', 'Manifesto assinado pelo operador logístico — sem baixa no SSW'),
    'nao_exige': ('verde', 'Cliente não exige'),
    'sem_entrega': ('verde', 'Complemento de frete — sem entrega'),
    'primeira_perna': ('verde', '1ª perna até Uberlândia — não exige comprovante'),
}
NAO_COBRA = ('nao_exige', 'sem_entrega', 'primeira_perna')     # CT-e que não pedem comprovante a este CTRB
OK_MANIFESTO = ('ok_manifesto', 'ok_manifesto_sem_baixa')
# Regra 4 da diretoria (07/12/2026): carga consolidada de um cliente com operador logístico, CIF e FOB juntos — o manifesto
# (DAMDFE) assinado/carimbado pelo operador logístico vale como comprovante de TODOS os CT-e dele, de qualquer
# pagador. Liga por cliente (`comprov_regras.manifesto_vale`) e SÓ vale no CTRB que leva CIF e FOB juntos (CT-e do
# cliente da regra E de outro pagador): a carga normal do mesmo cliente segue a regra `exige` (usuário, 07/12/2026). A folha é amarrada ao CTRB pelo nº do MDF-e (relatório
# 200, desde 25/10/2026) ou, sem ele, pela lista de CTRC que a IA copia da folha (o DAMDFE não traz o código do
# manifesto do SSW). A assinatura pode estar no DAMDFE ou no verso "recebimento pelo operador logístico".
MAN_MIN_BATEM = 3              # pela lista: CTRC da folha que são deste CTRB...
MAN_MIN_FRACAO = 0.8           # ...e a fração dos CTRC lidos que são dele (1 ou 2 lidos errado passam)
# situação do CTRB (a pior dos CT-e que exigem comprovante)
GERAL = {
    'falta': ('vermelho', 'Falta comprovante'),
    'divergente': ('amarelo', 'Comprovante não bate'),
    'aguardando': ('cinza', 'Aguardando leitura'),
    'completo': ('verde', 'Comprovantes completos'),
    'nao_exige': ('verde', 'Não exige comprovante'),
    'sem_cte': ('info', 'Sem CT-e'),
    'fora_bi': ('info', 'CTRB fora do BI'),
}
ORDEM_GERAL = ['falta', 'divergente', 'aguardando', 'sem_cte', 'fora_bi', 'completo', 'nao_exige']
# 07/12/2026 — a aba Comprovantes nova (aprovada pelo usuário): o funil do saldo PENDENTE no 477, qualquer data.
# Cada CT-e cai em UM estado; "incompleto" e "não chegou" sempre com UM motivo de uma lista fixa. O CTRB fica no PIOR
# estado dos seus CT-e. Liberado = todos ok (a trava dos casos abertos — "segurar" — a tela junta pela fila).
ESTADOS = {'nao_chegou': 'Não chegou', 'incompleto': 'Incompleto', 'sem_cte': 'Sem CT-e · conferir',
           'processando': 'Processando', 'ok': 'Liberado'}
# CTRB sem CT-e nenhum (sem manifesto, ou manifesto sem CT-e — diária, complemento, reemissão ou vínculo que não chegou ao
# BI): não há comprovante a cobrar, mas também não há receita — NÃO libera, vai para conferir (usuário, 07/12/2026:
# "tudo em conferir, depois se passarem alguma regra a gente revê"; inclusive a diária)
ESTADO_ORDEM = ('nao_chegou', 'incompleto', 'processando', 'ok')          # o pior primeiro
MOTIVOS = {
    # incompleto: o comprovante chegou, mas não serve como está
    'falta_canhoto': 'Falta canhoto da NF', 'falta_formulario': 'Falta formulário da NF', 'falta_dacte': 'Falta o DACTE',
    'falta_palete': 'Falta canhoto/vale de palete', 'falta_recibo': 'Falta recibo de descarga',
    'doc_errado': 'Documento errado',
    'sem_assinatura': 'Sem assinatura nem carimbo', 'duvidoso': 'Leitura duvidosa', 'fora_lista': 'Lançado fora da lista',
    # não chegou
    'sem_foto': 'Entregue, sem foto', 'nao_entregue': 'Não entregue no SSW', 'so_app': 'Só baixa pelo app',
    # liberado, com aviso para a operação
    'sem_baixa': 'Pelo manifesto, sem baixa no SSW', 'palete_dispensada': 'NF de palete dispensada (local)',
    # sem CT-e
    'sem_manifesto': 'Sem manifesto', 'manifesto_sem_cte': 'Manifesto sem CT-e',
}


def _doc(s):
    return re.sub(r'[^A-Z0-9]', '', str(s or '').upper())


def _cte_robo(e, ce):
    """O CT-e como o robô abre na 101 (AAA000000-0). CT-e que ainda não está no BI vem só pela chave sem o traço
    (AAA0000000) e o robô recusava ("fora do formato") — põe o traço antes do dígito."""
    if e.get('cte'):
        return e['cte']
    d = _doc(ce)
    return f'{d[:9]}-{d[9]}' if re.fullmatch(r'[A-Z]{3}\d{7}', d) else ce


def _cidade(s):
    """'Uberlândia / mg' → 'UBERLANDIA/MG' (o 073 e o 455 escrevem 'CIDADE/UF' em maiúsculas, mas sem garantia)."""
    t = unicodedata.normalize('NFD', str(s or '')).encode('ascii', 'ignore').decode().upper()
    return re.sub(r'\s*/\s*', '/', re.sub(r'\s+', ' ', t)).strip()


def saldo_de_terceiro(f, pacote):
    """A parcela que aparece na aba Saldos: SALDO de CTRB que não é FROTA (07/12/2026: frota não recebe saldo — "não
    precisa pagar, são frotas"). Só sai da TELA: o robô e a IA continuam lendo o comprovante da frota ("deixa o robô
    ler pra gente saber; depois vemos a tratativa") — `pendentes` e `ctes_da_fila` usam todo saldo."""
    if f.get('tipo_pag') != 'saldo':
        return False
    return (f.get('tipo') or (pacote['ctrbs'].get(f['ctrb']) or {}).get('tipo') or '').upper() != 'FROTA'


def primeira_perna(c, e):
    """O CTRB `c` é a 1ª perna do CT-e `e` numa viagem quebrada no hub: agregado, termina em Uberlândia, e o CT-e
    entrega noutra cidade. Sem a cidade de entrega do CT-e não dá para dizer → False (segue a regra do cliente)."""
    if (c.get('tipo') or '').upper() not in TIPOS_1A_PERNA:
        return False
    d_ctrb, d_cte = _cidade(c.get('d')), _cidade(e.get('d'))
    return d_ctrb in HUBS_1A_PERNA and bool(d_cte) and d_cte not in HUBS_1A_PERNA


def pode_sair(emissao):
    """A 1ª semana (a quinta dela, ISO) a pelo menos DIAS_MIN_SALDO dias da emissão do CTRB. None
    sem a emissão. 21/12/2026: conta até a QUINTA da semana mesmo com feriado (`calendario_pag.pode_sair`); o feriado só
    muda o dia em que o saldo sai."""
    try:
        return cal.pode_sair(emissao, DIAS_MIN_SALDO).isoformat()
    except ValueError:
        return None


def chave_cliente(cnpj, nome, grupos=None):
    """A chave do cliente como no Faturamento: raiz do CNPJ já no grupo econômico; sem CNPJ, o nome."""
    d = re.sub(r'\D', '', str(cnpj or ''))
    if len(d) >= 8:
        r = d[:8]
        return (grupos or {}).get(r, r)
    nome = str(nome or '').strip().upper()
    return f'nome::{nome}' if nome else None


def raiz_fmt(chave):
    if not chave or chave.startswith('nome::'):
        return 'sem CNPJ'
    return f'{chave[:2]}.{chave[2:5]}.{chave[5:8]}'


def cte_fiscal(chave):
    """Chave de 44 dígitos → (série, número) como estão impressos no DACTE: posições 23–25 e 26–34."""
    d = re.sub(r'\D', '', str(chave or ''))
    if len(d) != 44:
        return None, None
    return str(int(d[22:25])), str(int(d[25:34]))


# ── banco ────────────────────────────────────────────────────────────────────────────────────────────
DDL = """
CREATE TABLE IF NOT EXISTS comprov_regras (
    raiz            TEXT PRIMARY KEY,           -- raiz do CNPJ do tomador (já no grupo econômico) ou 'nome::…'
    nome            TEXT,
    exige           TEXT NOT NULL,              -- nf_cte | nf | cte | form_nf | nf_ou_cte | nenhum
    obs             TEXT,
    criado_em       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    criado_por      TEXT,
    atualizado_em   TIMESTAMPTZ,
    atualizado_por  TEXT
);
CREATE TABLE IF NOT EXISTS comprov_regras_hist (
    id          SERIAL PRIMARY KEY,
    raiz        TEXT NOT NULL,
    de          TEXT,
    para        TEXT NOT NULL,
    obs         TEXT,
    usuario     TEXT,
    em          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS ix_comprov_regras_hist ON comprov_regras_hist (raiz, em DESC);
-- o que o robô leu no SSW, por CT-e (etapa 2): o comprovante é do CT-e, não do CTRB — o mesmo CT-e em dois
-- CTRBs (trecho e entrega) usa a mesma leitura
CREATE TABLE IF NOT EXISTS comprov_cte (
    ctrc            TEXT PRIMARY KEY,           -- CT-e do SSW sem pontuação ('UDI0012345')
    ctrb            TEXT,                       -- o CTRB em que o robô o encontrou
    tem_comprovante BOOLEAN NOT NULL,           -- o link "Comprovante" da tela 101 está ativo
    entrega_em      DATE,                       -- "ENTREGA REALIZADA EM dd/mm/aa" (a baixa no SSW)
    baixa_texto     TEXT,
    imagens         TEXT[] NOT NULL DEFAULT '{}',   -- sha256 das imagens guardadas
    lido_em         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    veredito        TEXT,                       -- ok | ok_ressalva | canhoto_pendente | divergente | ilegivel (etapa 3)
    motivo          TEXT,
    conferido_em    TIMESTAMPTZ
);
-- etapa 2 (17/11/2026): o que a tela 101 diz da entrega. O teste de 20 CTRBs mostrou que quem não tem
-- comprovante quase sempre nem foi entregue no SSW ("82-SAIDA DE UNIDADE") — a tela separa os dois casos
ALTER TABLE comprov_cte ADD COLUMN IF NOT EXISTS situacao_atual TEXT;   -- '1-MERCADORIA ENTREGUE', '82-SAIDA DE UNIDADE'
ALTER TABLE comprov_cte ADD COLUMN IF NOT EXISTS situacao_em DATE;
ALTER TABLE comprov_cte ADD COLUMN IF NOT EXISTS baixa_tipo TEXT;       -- scan (SSWScan) | manual (opção 038)
ALTER TABLE comprov_cte ADD COLUMN IF NOT EXISTS recebido_por TEXT;     -- da baixa manual ("CARIMBO", "RUBRICA", nome)
ALTER TABLE comprov_cte ADD COLUMN IF NOT EXISTS erro TEXT;             -- o robô não achou o CT-e ou a tela não abriu
ALTER TABLE comprov_cte ADD COLUMN IF NOT EXISTS contagem JSONB;        -- 09/12/2026: a IA contou os canhotos com as fotos juntas
-- cada imagem uma vez só (o mesmo carimbo pode valer para vários CT-e); o arquivo fica em pasta_imagens()
CREATE TABLE IF NOT EXISTS comprov_imagem (
    sha256      TEXT PRIMARY KEY,
    bytes       INTEGER NOT NULL,
    arquivo     TEXT NOT NULL,                  -- relativo a pasta_imagens(): ab/abcdef….jpg
    recebida_em TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    leitura     JSONB,                          -- o que a IA leu, às cegas (etapa 3)
    modelo      TEXT,
    lida_em     TIMESTAMPTZ
);
-- 25/11/2026: quem lançou a baixa/o comprovante. O motorista que baixa pelo app do SSW ("SSW Mobile") não libera
-- o saldo — falta o físico; só a equipe da lista abaixo pode lançar comprovante. As linhas da tela Ocorrências
-- da 101 (login, ocorrência, texto) ficam aqui; NULL = ainda não lidas.
ALTER TABLE comprov_cte ADD COLUMN IF NOT EXISTS ocorrencias JSONB;
ALTER TABLE comprov_cte ADD COLUMN IF NOT EXISTS mobile BOOLEAN;          -- o link "Mobile" das Ocorrências está ativo
-- 04/12/2026: o comprovante nem sempre está no link "Comprovante" da 101 — os canhotos costumam ir numa ocorrência
-- "06 - INFORMACAO COMPLEMENTAR" com imagem, e o visualizador tem páginas. Captura 2 = o robô baixa a imagem de toda
-- ocorrência, página por página. NULL/1 = só o link (o painel pede de novo).
ALTER TABLE comprov_cte ADD COLUMN IF NOT EXISTS captura_v SMALLINT;
ALTER TABLE comprov_cte ADD COLUMN IF NOT EXISTS imagens_info JSONB;      -- de onde veio cada imagem (ordem de `imagens`)
-- 07/12/2026: TODAS as NFs do CT-e, do XML oficial que o robô baixa na 101 (o BI traz só uma). NULL = não lida
ALTER TABLE comprov_cte ADD COLUMN IF NOT EXISTS nfs JSONB;
ALTER TABLE comprov_cte ADD COLUMN IF NOT EXISTS nfs_em TIMESTAMPTZ;
-- 10/12/2026: o SSW não tem XML para este documento (série de serviço municipal, ex. UDS: o link "XML" da 101 vem
-- escondido). O robô avisa uma vez e o painel para de pedir a lista de NFs a cada rodada.
ALTER TABLE comprov_cte ADD COLUMN IF NOT EXISTS sem_xml BOOLEAN;
-- 07/12/2026: regra 4 da diretoria — o manifesto assinado pelo operador logístico vale (além da regra `exige`)
ALTER TABLE comprov_regras ADD COLUMN IF NOT EXISTS manifesto_vale BOOLEAN NOT NULL DEFAULT FALSE;
-- 08/12/2026: palete e destino por cliente (planilha COMPROVANTES) e o palete por local de descarga (planilha de paletes)
ALTER TABLE comprov_regras ADD COLUMN IF NOT EXISTS palete TEXT NOT NULL DEFAULT 'nao';
ALTER TABLE comprov_regras ADD COLUMN IF NOT EXISTS palete_local BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE comprov_regras ADD COLUMN IF NOT EXISTS destino_proprio_cte BOOLEAN NOT NULL DEFAULT FALSE;
CREATE TABLE IF NOT EXISTS comprov_palete_local (
    cnpj          TEXT PRIMARY KEY,         -- CNPJ do local de descarga (14 dígitos)
    regra         TEXT NOT NULL,            -- fica_canhoto | fica_vale | devolve
    nome          TEXT,
    importado_em  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
-- 08/12/2026: bloqueio manual do saldo, por CTRB (sem pontuação); o registro nunca é apagado — desbloquear preenche
-- o desbloqueio. No máximo um bloqueio em vigor por CTRB
CREATE TABLE IF NOT EXISTS comprov_bloqueio (
    id               SERIAL PRIMARY KEY,
    ctrb             TEXT NOT NULL,
    motivo           TEXT NOT NULL,
    obs              TEXT,
    bloqueado_por    TEXT,
    bloqueado_em     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    desbloqueado_por TEXT,
    desbloqueado_em  TIMESTAMPTZ,
    desbloqueio_obs  TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_comprov_bloqueio_vigor ON comprov_bloqueio (ctrb) WHERE desbloqueado_em IS NULL;
-- 08/12/2026: liberação manual do saldo — 'manual' (exceção: passa por cima de tudo, até do bloqueio, com a data de
-- pagamento escolhida) e '7dias' (só tira a espera da regra dos 7 dias; o comprovante continua tendo de estar ok).
-- Por CTRB; o registro nunca é apagado — desfazer preenche o desfeito_*. No máximo uma de cada tipo em vigor
CREATE TABLE IF NOT EXISTS comprov_liberacao (
    id            SERIAL PRIMARY KEY,
    ctrb          TEXT NOT NULL,
    tipo          TEXT NOT NULL,
    data_pgto     DATE,
    obs           TEXT NOT NULL,
    liberado_por  TEXT,
    liberado_em   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    desfeito_por  TEXT,
    desfeito_em   TIMESTAMPTZ,
    desfeito_obs  TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_comprov_liberacao_vigor ON comprov_liberacao (ctrb, tipo) WHERE desfeito_em IS NULL;
-- 08/12/2026: o lote da quinta, corte na terça às 18:00 (o que estava liberado no corte); uma linha por saldo
CREATE TABLE IF NOT EXISTS comprov_lote_fechamento (
    quinta      DATE PRIMARY KEY,
    fechado_em  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    n           INTEGER NOT NULL,
    valor       NUMERIC NOT NULL,
    por         TEXT
);
CREATE TABLE IF NOT EXISTS comprov_lote (
    quinta  DATE NOT NULL,
    ctrb    TEXT NOT NULL,                  -- sem pontuação
    lanc    TEXT NOT NULL DEFAULT '',       -- o lançamento do 477 (a parcela de saldo)
    valor   NUMERIC,
    PRIMARY KEY (quinta, ctrb, lanc)
);
-- os logins do SSW que podem lançar comprovante (a lista é da empresa: fica no banco, não no código)
CREATE TABLE IF NOT EXISTS comprov_usuarios (
    login         TEXT PRIMARY KEY,             -- login do SSW, minúsculo
    nome          TEXT,
    ativo         BOOLEAN NOT NULL DEFAULT TRUE,
    incluido_em   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    incluido_por  TEXT,
    removido_em   TIMESTAMPTZ,
    removido_por  TEXT
);
-- 09/12/2026: o botao do painel que roda o robo da 475 (data de pagamento) no servidor da empresa. O painel nao alcanca
-- o servidor: ele pergunta a cada minuto se ha pedido (rota do robo), roda e devolve a saida. Nunca apagado.
CREATE TABLE IF NOT EXISTS comprov_475_pedido (
    id            SERIAL PRIMARY KEY,
    tipo          TEXT NOT NULL,                -- simular | efetivar
    pedido_por    TEXT,
    pedido_em     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    simulacao_id  INTEGER,                      -- o efetivar aponta a simulacao em que se baseou
    status        TEXT NOT NULL DEFAULT 'fila', -- fila | rodando | ok | parou | erro | expirado
    iniciado_em   TIMESTAMPTZ,
    fim_em        TIMESTAMPTZ,
    resultado     TEXT,
    resumo        JSONB,
    saida         TEXT
);
CREATE TABLE IF NOT EXISTS comprov_475_robo (
    id        INTEGER PRIMARY KEY DEFAULT 1,
    visto_em  TIMESTAMPTZ,
    maquina   TEXT
);
"""


# ── quem lançou o comprovante (25/11/2026) ───────────────────────────────────────────────────────────
MAX_OCORR = 80


def _quando(s):
    """'19/11/26 08:36' → (2026, 11, 19, 8, 36), para ordenar; None se não der."""
    m = re.match(r'(\d{2})/(\d{2})/(\d{2,4})\s+(\d{2}):(\d{2})', str(s or '').strip())
    if not m:
        return None
    a = int(m.group(3))
    return (a + 2000 if a < 100 else a, int(m.group(2)), int(m.group(1)), int(m.group(4)), int(m.group(5)))


def tipo_ocorrencia(o):
    """O que uma linha da tela Ocorrências diz da entrega: 'app' (baixa/comprovante pelo SSW Mobile do motorista),
    'fisico' ("DOCUMENTOS RECEBIDOS", "COMPROVANTE RECEBIDO", canhotos), 'baixa' (01 - MERCADORIA ENTREGUE,
    opção 038), 'comprovante' (SSWScan, opção 398, anexado) — ou None (saída de unidade, fatura…)."""
    t = str(o.get('texto') or '').upper()
    oc = str(o.get('ocorrencia') or '').strip()
    if 'SSWMOBILE' in t or 'SSW MOBILE' in t:
        return 'app'
    if 'REMOVIDO' in t:
        return None                      # "COMPROVANTE DE ENTREGA REMOVIDO": o link da 101 diz se ainda há
    if re.search(r'\bDOCUMENTOS?\s+REC', t) or 'COMPROVANTE RECEBIDO' in t or 'CANHOTO' in t:
        return 'fisico'
    if oc.startswith('01'):
        return 'baixa'
    if oc.startswith('19') or 'SSWSCAN' in t or 'OPC 398' in t or 'COMPROVANTE' in t:
        return 'comprovante'
    if 'OPC 038' in t or 'ENTREGA REALIZADA' in t or 'MERCADORIA ENTREGUE' in t:
        return 'baixa'
    return None


def autoria(ocorrencias, usuarios):
    """Quem lançou a entrega do CT-e, contra a lista da empresa (`usuarios`: logins).
    → {'estado': 'ok' | 'app' | 'fora' | 'sem_autor' | None, 'linhas': [...], 'fora': [...], 'por': [...]}

    - 'fora': alguém fora da lista lançou baixa ou comprovante (não vale nem com outra pessoa da lista junto);
    - 'app': o motorista baixou pelo app e ninguém da lista registrou nada DEPOIS (o físico não chegou);
    - 'sem_autor': nenhuma linha de baixa/comprovante (a tela mudou? o texto é outro?) — conferir à mão;
    - None: as ocorrências ainda não foram lidas."""
    if ocorrencias is None:
        return {'estado': None, 'linhas': [], 'fora': [], 'por': []}
    us = {str(u).strip().lower() for u in usuarios or () if str(u).strip()}
    linhas = []
    for o in ocorrencias:
        tp = tipo_ocorrencia(o)
        if not tp:
            continue
        login = str(o.get('usuario') or '').strip().lower()
        linhas.append({'tipo': tp, 'usuario': login, 'em': o.get('em'), 'ocorrencia': o.get('ocorrencia'),
                       'texto': (o.get('texto') or '')[:160], 'na_lista': tp != 'app' and login in us})
    fora = sorted({l['usuario'] or '(sem login)' for l in linhas if l['tipo'] != 'app' and not l['na_lista']})
    boas = [l for l in linhas if l['na_lista']]
    app = [l for l in linhas if l['tipo'] == 'app']
    if fora:
        estado = 'fora'
    elif app:
        ult_app = max(_quando(l['em']) or (0,) for l in app)
        estado = 'ok' if any((_quando(l['em']) or (0,)) >= ult_app for l in boas) else 'app'
    elif not boas:
        estado = 'sem_autor'
    else:
        estado = 'ok'
    return {'estado': estado, 'linhas': linhas, 'fora': fora, 'por': sorted({l['usuario'] for l in boas})}


def _ocorrencias_validas(lista):
    """As linhas que o robô mandou, limpas e cortadas (vêm de fora: só texto curto). None = não lidas."""
    if lista is None:
        return None
    if not isinstance(lista, list):
        raise ValueError('Ocorrências em formato inválido.')
    out = []
    for o in lista[:MAX_OCORR]:
        if not isinstance(o, dict):
            raise ValueError('Ocorrência em formato inválido.')
        out.append({'em': str(o.get('em') or '')[:20], 'local': str(o.get('local') or '')[:20],
                    'usuario': str(o.get('usuario') or '').strip().lower()[:30],
                    'ocorrencia': str(o.get('ocorrencia') or '')[:80], 'texto': str(o.get('texto') or '')[:300],
                    'imagem': bool(o.get('imagem'))})
    return out


def usuarios(cur, todos=False):
    """Os logins que podem lançar comprovante. `todos`: com os removidos, para a tela."""
    cur.execute("""SELECT login, nome, ativo, incluido_em, incluido_por, removido_em, removido_por
                     FROM comprov_usuarios""" + ("" if todos else " WHERE ativo") + " ORDER BY ativo DESC, login")
    return [{'login': r[0], 'nome': r[1], 'ativo': r[2], 'incluido_em': r[3].isoformat() if r[3] else None,
             'incluido_por': r[4], 'removido_em': r[5].isoformat() if r[5] else None, 'removido_por': r[6]}
            for r in cur.fetchall()]


def incluir_usuarios(cur, texto, usuario):
    """Inclui um ou vários logins do SSW (separados por vírgula, espaço ou linha). Devolve os logins."""
    logins = list(dict.fromkeys(x.lower() for x in re.split(r'[\s,;]+', str(texto or '')) if x))
    if not logins:
        raise ValueError('Digite o login do SSW, como aparece na tela de Ocorrências.')
    ruins = [x for x in logins if not re.fullmatch(r'[a-z0-9._-]{2,30}', x)]
    if ruins:
        raise ValueError(f"Login inválido: {', '.join(ruins)} (só letras, números, ponto e hífen).")
    for lg in logins:
        cur.execute("""INSERT INTO comprov_usuarios (login, incluido_por) VALUES (%s, %s)
                       ON CONFLICT (login) DO UPDATE SET ativo = TRUE, incluido_em = NOW(),
                           incluido_por = EXCLUDED.incluido_por, removido_em = NULL, removido_por = NULL
                       WHERE NOT comprov_usuarios.ativo""", (lg, usuario))
    return logins


def remover_usuario(cur, login, usuario):
    cur.execute("""UPDATE comprov_usuarios SET ativo = FALSE, removido_em = NOW(), removido_por = %s
                    WHERE login = %s AND ativo""", (usuario, str(login or '').strip().lower()))
    return cur.rowcount > 0


# ── o robô (etapa 2) ─────────────────────────────────────────────────────────────────────────────────
RELER_HORAS = 6                 # CT-e sem comprovante é relido no máximo a cada 6 h
CAPTURA_V = 2                   # 04/12/2026: imagens das ocorrências e páginas; leitura de captura menor é pedida de novo
MAX_IMAGENS_CTE = 80            # teto por CT-e (há cliente com um formulário por NF: já vimos 25)
RELER_SE = ('canhoto_pendente', 'divergente', 'ilegivel', 'ok_ressalva')   # o canhoto pode ser lançado depois
MAX_IMAGEM = 5 * 1024 * 1024    # a do SSW tem ~70 KB (600×850); 5 MB é folga para scan colorido


def pasta_imagens():
    """COMPROV_DIR; senão uma subpasta do volume dos canhotos (já montado em produção); senão ao lado do código."""
    if os.getenv('COMPROV_DIR'):
        return os.getenv('COMPROV_DIR')
    if os.getenv('CANHOTO_DIR'):
        return os.path.join(os.getenv('CANHOTO_DIR'), 'ssw')
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), 'comprovantes_ssw')


def chave_robo_ok(recebida):
    """O robô se identifica pelo cabeçalho X-Robo-Chave = COMPROV_ROBO_CHAVE. Sem a variável, ninguém entra."""
    esperada = os.getenv('COMPROV_ROBO_CHAVE') or ''
    return len(esperada) >= 32 and hmac.compare_digest(str(recebida or ''), esperada)


def _data_br(s):
    m = re.fullmatch(r'(\d{2})/(\d{2})/(\d{2,4})', str(s or '').strip())
    if not m:
        return None
    a = int(m.group(3))
    try:
        return date(a + 2000 if a < 100 else a, int(m.group(2)), int(m.group(1)))
    except ValueError:
        return None


def _precisa_ler(lt, agora, corte=None):
    """O CT-e (o que o robô já leu dele: `lt`) precisa de leitura completa no SSW? `corte` (com fuso): a releitura
    geral da terça (18:00 ou 21:00) — o que foi lido antes dela é relido na hora, sem esperar RELER_HORAS."""
    if not lt:
        return True
    if (lt.get('captura_v') or 1) < CAPTURA_V:
        return True                               # lido só pelo link do comprovante: faltam as ocorrências
    if lt.get('n_imagens'):                        # 08/12/2026: foto de ocorrência conta (antes só com o link)
        aut = (lt.get('autoria') or {}).get('estado')
        if aut is None:
            return True                           # lido antes de 25/11: falta ler quem lançou
        if aut in ('ok', 'fora') and lt.get('veredito') not in RELER_SE:
            return False                          # fechado, ou é com o financeiro: reler não muda
        # canhoto pendente / não bate: o canhoto pode ser lançado depois numa ocorrência — relê a cada
        # RELER_HORAS (as imagens que já vieram têm o mesmo hash: a IA não lê de novo)
        # 'app' / 'sem_autor': o físico pode chegar — relê a cada RELER_HORAS
    if lt.get('lido_em') and not lt.get('erro'):  # o que o robô não conseguiu ler volta na hora
        lido = datetime.fromisoformat(lt['lido_em'])
        if corte and lido < corte <= agora:
            return True     # 08/12/2026: lido antes do corte de terça — a rodada das 18:00 relê tudo (sem isso, o que a
                            # das 12:00 leu só voltava 6 h depois, e o canhoto lançado à tarde ficava fora do lote)
        if agora - lido < timedelta(hours=RELER_HORAS):
            return False
    return True


def pendentes(pacote, regs, leit, grupos=None, quinta=None, agora=None):
    """O que o robô tem de ler: os CTRBs com saldo programado e os CT-e deles que exigem comprovante e ainda não
    têm imagem. Primeiro os da quinta (e os parados), depois os das próximas. CT-e sem comprovante é relido a cada
    RELER_HORAS; com imagem guardada, só se falta ler quem lançou (na hora) ou se a baixa foi pelo app / sem autor
    (a cada RELER_HORAS: o físico pode chegar). CT-e que não precisa de leitura mas ainda não tem a lista de NFs
    (07/12/2026) vai em `so_nfs`: o robô só baixa o XML. CT-e relido que JÁ tem a lista vai em `com_nfs`: o robô
    não baixa o XML de novo (o CT-e autorizado não muda; sem `nfs` na leitura, fica a lista gravada)."""
    agora = agora or datetime.now(timezone.utc)
    corte = releitura_do_lote(quinta, agora) if quinta else None
    lista, vistos = [], set()
    for f in sorted((f for f in pacote['fila'] if f['tipo_pag'] == 'saldo'),
                    key=lambda f: (0 if (not f.get('lote') or not quinta or f['lote'] <= quinta) else 1,
                                   f.get('lote') or f.get('venc') or '')):
        k = f['ctrb']
        c = pacote['ctrbs'].get(k)
        if k in vistos or not c:
            continue
        vistos.add(k)
        ler, so, com = [], [], []
        for ce in c.get('ctes') or []:
            e = pacote['ctes'].get(ce) or {}
            if status_cte(e, exige_do_cte(e, regs, grupos), None) != 'sem_leitura':
                continue                        # não exige ou não tem entrega
            if primeira_perna(c, e):
                continue                        # 1ª perna até o hub: este saldo não depende do comprovante
                                                # (o CTRB que entrega pede o mesmo CT-e, se tiver saldo)
            lt = leit.get(_doc(e.get('cte') or ce))
            if _precisa_ler(lt, agora, corte):
                ler.append(_cte_robo(e, ce))
                if lt and lt.get('nfs') is not None:
                    com.append(_cte_robo(e, ce))   # a lista de NFs já está aqui (o XML não muda): o robô pula o XML
                elif lt and lt.get('sem_xml'):
                    com.append(_cte_robo(e, ce))   # 10/12/2026: o SSW não tem XML deste documento — nem tenta
            elif lt.get('nfs') is None and not lt.get('sem_xml'):   # em dia, sem a lista de NFs: só o XML
                ler.append(_cte_robo(e, ce))
                so.append(_cte_robo(e, ce))
        if ler:
            lista.append({'ctrb': k, 'ctrcs': ler, 'so_nfs': so, 'com_nfs': com, 'n_ctes': len(c.get('ctes') or []),
                          'lote': f.get('lote')})
    return lista


def gravar_leitura(cur, d, pasta=None):
    """Grava o que o robô leu de UM CT-e. As imagens chegam em base64; o sha256 é recalculado aqui (o nome do
    arquivo é o próprio hash: a mesma imagem em dois CT-e é guardada uma vez). Imagem nova ou trocada zera a
    conferência da IA, que roda de novo."""
    ctrc = _doc(d.get('ctrc'))
    if not re.fullmatch(r'[A-Z]{3}\d{7}', ctrc):
        raise ValueError('CT-e inválido.')
    nfs = _nfs_validas(d.get('nfs'))
    sem_xml = d.get('sem_xml') is True and nfs is None      # 10/12/2026: o link "XML" da 101 veio escondido
    if d.get('so_nfs'):                 # 07/12/2026: CT-e já lido, o robô só trouxe a lista de NFs do XML
        if nfs is None:
            if sem_xml:
                cur.execute("UPDATE comprov_cte SET sem_xml = TRUE WHERE ctrc = %s", (ctrc,))
            return {'ctrc': ctrc, 'so_nfs': True, 'nfs': None, 'nfs_mudou': False, 'sem_xml': sem_xml}
        cur.execute("SELECT nfs FROM comprov_cte WHERE ctrc = %s", (ctrc,))
        r = cur.fetchone()
        if not r:
            raise ValueError('Lista de NFs de um CT-e que o robô ainda não leu.')
        cur.execute("UPDATE comprov_cte SET nfs = %s, nfs_em = NOW() WHERE ctrc = %s",
                    (json.dumps(nfs, ensure_ascii=False), ctrc))
        return {'ctrc': ctrc, 'so_nfs': True, 'nfs': len(nfs), 'nfs_mudou': r[0] != nfs}
    ctrb = (d.get('ctrb') or '').strip().upper()[:12] or None
    pasta = pasta or pasta_imagens()
    shas, info = [], []
    ims = d.get('imagens') or []
    if not isinstance(ims, list) or len(ims) > MAX_IMAGENS_CTE:
        raise ValueError(f'Imagens demais para um CT-e (máximo {MAX_IMAGENS_CTE}).')
    for im in ims:
        try:
            b = base64.b64decode(im.get('b64') or '', validate=True)
        except Exception:
            raise ValueError('Imagem em base64 inválida.')
        if not b.startswith(b'\xff\xd8') or len(b) > MAX_IMAGEM:
            raise ValueError('A imagem não é um JPEG ou passou de 5 MB.')
        sha = hashlib.sha256(b).hexdigest()
        if im.get('sha') and im['sha'] != sha:
            raise ValueError('O hash da imagem não confere (chegou corrompida).')
        rel = f'{sha[:2]}/{sha}.jpg'
        destino = os.path.join(pasta, rel)
        if not os.path.exists(destino):
            os.makedirs(os.path.dirname(destino), exist_ok=True)
            tmp = destino + '.tmp'
            with open(tmp, 'wb') as fh:
                fh.write(b)
            os.replace(tmp, destino)
        cur.execute("""INSERT INTO comprov_imagem (sha256, bytes, arquivo) VALUES (%s, %s, %s)
                       ON CONFLICT (sha256) DO NOTHING""", (sha, len(b), rel))
        if sha not in shas:
            shas.append(sha)
            pag = im.get('pagina')
            info.append({'origem': 'ocorrencia' if im.get('origem') == 'ocorrencia' else 'comprovante',
                         'pagina': pag if isinstance(pag, int) and 0 < pag < 1000 else None,
                         'ocorrencia': str(im.get('ocorrencia') or '')[:80] or None,
                         'em': str(im.get('em') or '')[:20] or None,
                         'usuario': str(im.get('usuario') or '').strip().lower()[:30] or None})
    cap = d.get('captura_v')
    captura = cap if isinstance(cap, int) and 0 < cap < 100 else None
    tem = bool(d.get('tem_comprovante'))
    erro = (d.get('erro') or '').strip()[:300] or None
    if tem and not shas and not erro:
        erro = 'o link do comprovante está ativo, mas a imagem não veio'
    baixa = d.get('baixa_tipo') if d.get('baixa_tipo') in ('scan', 'manual', 'app') else None
    ocorr = _ocorrencias_validas(d.get('ocorrencias'))
    mobile = d.get('mobile') if isinstance(d.get('mobile'), bool) else None
    cur.execute("SELECT nfs FROM comprov_cte WHERE ctrc = %s", (ctrc,))
    r = cur.fetchone()
    nfs_mudou = nfs is not None and (r[0] if r else None) != nfs
    nfs_js = json.dumps(nfs, ensure_ascii=False) if nfs is not None else None
    cur.execute("""
        INSERT INTO comprov_cte (ctrc, ctrb, tem_comprovante, entrega_em, baixa_texto, imagens, lido_em,
                                 situacao_atual, situacao_em, baixa_tipo, recebido_por, erro, ocorrencias, mobile,
                                 captura_v, imagens_info, nfs, nfs_em, sem_xml)
        VALUES (%s, %s, %s, %s, %s, %s, NOW(), %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                CASE WHEN %s::jsonb IS NULL THEN NULL ELSE NOW() END, %s)
        ON CONFLICT (ctrc) DO UPDATE SET
            sem_xml = COALESCE(EXCLUDED.sem_xml, comprov_cte.sem_xml),
            nfs = COALESCE(EXCLUDED.nfs, comprov_cte.nfs),     -- XML que não baixou desta vez: fica a lista que havia
            nfs_em = COALESCE(EXCLUDED.nfs_em, comprov_cte.nfs_em),
            ctrb = EXCLUDED.ctrb, tem_comprovante = EXCLUDED.tem_comprovante, entrega_em = EXCLUDED.entrega_em,
            baixa_texto = EXCLUDED.baixa_texto, lido_em = NOW(), situacao_atual = EXCLUDED.situacao_atual,
            situacao_em = EXCLUDED.situacao_em, baixa_tipo = EXCLUDED.baixa_tipo, recebido_por = EXCLUDED.recebido_por,
            erro = EXCLUDED.erro, ocorrencias = EXCLUDED.ocorrencias, mobile = EXCLUDED.mobile,
            captura_v = EXCLUDED.captura_v, imagens_info = EXCLUDED.imagens_info,
            veredito = CASE WHEN comprov_cte.imagens = EXCLUDED.imagens THEN comprov_cte.veredito END,
            motivo = CASE WHEN comprov_cte.imagens = EXCLUDED.imagens THEN comprov_cte.motivo END,
            conferido_em = CASE WHEN comprov_cte.imagens = EXCLUDED.imagens THEN comprov_cte.conferido_em END,
            imagens = EXCLUDED.imagens""",
                (ctrc, ctrb, tem, _data_br(d.get('entrega_em')), (d.get('baixa_texto') or '')[:400] or None, shas,
                 (d.get('situacao_atual') or '').strip()[:60] or None, _data_br(d.get('situacao_em')), baixa,
                 (d.get('recebido_por') or '').strip()[:80] or None, erro,
                 json.dumps(ocorr, ensure_ascii=False) if ocorr is not None else None, mobile,
                 captura, json.dumps(info, ensure_ascii=False), nfs_js, nfs_js, True if sem_xml else None))
    return {'ctrc': ctrc, 'imagens': len(shas), 'tem_comprovante': tem,
            'nfs': len(nfs) if nfs is not None else None, 'nfs_mudou': nfs_mudou, 'sem_xml': sem_xml}


MAX_NFS_CTE = 1000


def _nfs_validas(lista):
    """A lista de NFs que o robô tirou do XML do CT-e (vem de fora: só o formato esperado). None = não lida."""
    if lista is None:
        return None
    if not isinstance(lista, list) or len(lista) > MAX_NFS_CTE:
        raise ValueError('Lista de NFs em formato inválido.')
    out = []
    for n in lista:
        if not isinstance(n, dict) or n.get('tipo') not in ('nfe', 'nf', 'outros'):
            raise ValueError('NF em formato inválido.')
        chave = re.sub(r'\D', '', str(n.get('chave') or ''))
        if n['tipo'] == 'nfe' and len(chave) != 44:
            raise ValueError('Chave de NF-e inválida.')
        num = str(n.get('numero') or '').strip()[:20]
        if n['tipo'] != 'outros' and not re.fullmatch(r'\d{1,9}', num):
            raise ValueError('Número de NF inválido.')
        out.append({'tipo': n['tipo'], 'chave': chave[:44], 'cnpj': re.sub(r'\D', '', str(n.get('cnpj') or ''))[:14],
                    'serie': re.sub(r'\D', '', str(n.get('serie') or ''))[:3], 'numero': num})
    return out


def nfs_canhoto(nfs):
    """Os nºs das NFs que pedem canhoto (NF-e e NF de papel; 'outros' — declaração etc. — não tem canhoto)."""
    return {str(int(n['numero'])) for n in nfs or [] if n.get('tipo') in ('nfe', 'nf') and str(n.get('numero') or '').isdigit()}


def arquivo_imagem(cur, sha):
    """Caminho do arquivo da imagem (para a tela), ou None."""
    if not re.fullmatch(r'[0-9a-f]{64}', sha or ''):
        return None
    cur.execute("SELECT arquivo FROM comprov_imagem WHERE sha256 = %s", (sha,))
    r = cur.fetchone()
    return os.path.join(pasta_imagens(), r[0]) if r else None


def garantir(cur):
    cur.execute(DDL)
    for raiz, (exige, obs) in SEMENTE.items():
        cur.execute("""INSERT INTO comprov_regras (raiz, exige, obs, criado_por) VALUES (%s, %s, %s, 'implantação')
                       ON CONFLICT (raiz) DO NOTHING""", (raiz, exige, obs))


def regras(cur):
    cur.execute("""SELECT raiz, nome, exige, obs, criado_em, criado_por, atualizado_em, atualizado_por, manifesto_vale,
                          palete, palete_local, destino_proprio_cte
                     FROM comprov_regras""")
    return {r[0]: {'raiz': r[0], 'nome': r[1], 'exige': r[2], 'obs': r[3],
                   'criado_em': r[4].isoformat() if r[4] else None, 'criado_por': r[5],
                   'atualizado_em': r[6].isoformat() if r[6] else None, 'atualizado_por': r[7],
                   'manifesto_vale': bool(r[8]), 'palete': r[9] or 'nao', 'palete_local': bool(r[10]),
                   'destino_proprio_cte': bool(r[11])}
            for r in cur.fetchall()}


TEXTO_HIST = {**EXIGE, 'manifesto_sim': 'Manifesto assinado vale', 'manifesto_nao': 'Manifesto não vale',
              **{f'palete:{k}': f'Palete: {v}' for k, v in {'nao': 'não tem', 'canhoto': 'canhoto da NF de palete',
                                                         'canhoto_ou_vale': 'canhoto ou vale',
                                                         'canhoto_vale_ou_contagem': 'canhoto, vale ou 1 canhoto a mais'}.items()},
              'palete_local:True': 'Palete por local de descarga', 'palete_local:False': 'Palete sem local de descarga',
              'destino_proprio_cte:True': 'Destino próprio: sem palete (transferência)', 'destino_proprio_cte:False': 'Destino próprio: regra normal'}


def historico(cur, raiz=None, limite=400):
    if raiz:
        cur.execute("""SELECT raiz, de, para, obs, usuario, em FROM comprov_regras_hist WHERE raiz = %s
                        ORDER BY em DESC, id DESC""", (raiz,))
    else:
        cur.execute("""SELECT raiz, de, para, obs, usuario, em FROM comprov_regras_hist
                        ORDER BY em DESC, id DESC LIMIT %s""", (limite,))
    return [{'raiz': r[0], 'de': r[1], 'de_texto': TEXTO_HIST.get(r[1], r[1] or '—'), 'para': r[2],
             'para_texto': TEXTO_HIST.get(r[2], r[2]), 'obs': r[3], 'usuario': r[4], 'em': r[5].isoformat() if r[5] else None}
            for r in cur.fetchall()]


def sincronizar(cur, clientes, existentes):
    """Cria com a regra padrão o cliente que apareceu num CTRB e ainda não tem regra; completa o nome."""
    novos = [(c['raiz'], c['nome'], PADRAO) for c in clientes if c['raiz'] not in existentes]
    for raiz, nome, exige in novos:
        cur.execute("""INSERT INTO comprov_regras (raiz, nome, exige, criado_por) VALUES (%s, %s, %s, 'automático')
                       ON CONFLICT (raiz) DO NOTHING""", (raiz, nome, exige))
    sem_nome = [(c['nome'], c['raiz']) for c in clientes
                if c['raiz'] in existentes and not existentes[c['raiz']].get('nome') and c['nome']]
    for nome, raiz in sem_nome:
        cur.execute("UPDATE comprov_regras SET nome = %s WHERE raiz = %s AND nome IS NULL", (nome, raiz))
    return len(novos)


def definir(cur, raiz, exige, obs, usuario, nome=None):
    """Muda a regra de um cliente, com histórico. Tirar a exigência pede o motivo (é o que deixa o saldo sair
    sem comprovante)."""
    raiz = str(raiz or '').strip()
    if exige not in EXIGE:
        raise ValueError('Regra inválida.')
    if not (re.fullmatch(r'\d{8}', raiz) or raiz.startswith('nome::')):
        raise ValueError('Cliente inválido.')
    obs = (obs or '').strip()[:400] or None
    if exige == 'nenhum' and not obs:
        raise ValueError('Diga em uma linha por que este cliente não precisa de comprovante (fica no histórico).')
    cur.execute("SELECT exige FROM comprov_regras WHERE raiz = %s", (raiz,))
    r = cur.fetchone()
    de = r[0] if r else None
    if de == exige and not obs:
        return False
    if r:
        cur.execute("""UPDATE comprov_regras SET exige = %s, obs = COALESCE(%s, obs), atualizado_em = NOW(),
                              atualizado_por = %s WHERE raiz = %s""", (exige, obs, usuario, raiz))
    else:
        cur.execute("""INSERT INTO comprov_regras (raiz, nome, exige, obs, criado_por, atualizado_em, atualizado_por)
                       VALUES (%s, %s, %s, %s, %s, NOW(), %s)""", (raiz, nome, exige, obs, usuario, usuario))
    cur.execute("INSERT INTO comprov_regras_hist (raiz, de, para, obs, usuario) VALUES (%s, %s, %s, %s, %s)",
                (raiz, de, exige, obs, usuario))
    return True


def definir_manifesto(cur, raiz, vale, usuario, nome=None):
    """Liga/desliga a regra 4 (o manifesto assinado pelo operador logístico vale) de um cliente, com histórico."""
    raiz = str(raiz or '').strip()
    if not (re.fullmatch(r'\d{8}', raiz) or raiz.startswith('nome::')):
        raise ValueError('Cliente inválido.')
    vale = bool(vale)
    cur.execute("SELECT manifesto_vale FROM comprov_regras WHERE raiz = %s", (raiz,))
    r = cur.fetchone()
    if r and bool(r[0]) == vale:
        return False
    if r:
        cur.execute("""UPDATE comprov_regras SET manifesto_vale = %s, atualizado_em = NOW(), atualizado_por = %s
                       WHERE raiz = %s""", (vale, usuario, raiz))
    else:
        cur.execute("""INSERT INTO comprov_regras (raiz, nome, exige, manifesto_vale, criado_por, atualizado_em,
                                                   atualizado_por) VALUES (%s, %s, %s, %s, %s, NOW(), %s)""",
                    (raiz, nome, PADRAO, vale, usuario, usuario))
    cur.execute("INSERT INTO comprov_regras_hist (raiz, de, para, obs, usuario) VALUES (%s, %s, %s, %s, %s)",
                (raiz, 'manifesto_sim' if not vale else 'manifesto_nao', 'manifesto_sim' if vale else 'manifesto_nao',
                 None, usuario))
    return True


def leituras(cur, ctrcs):
    """O que o robô leu no SSW para esses CT-e (chave = CT-e sem pontuação), com quem lançou (`autoria`) contra
    a lista de usuários do banco."""
    ks = sorted({_doc(c) for c in ctrcs if c})
    if not ks:
        return {}
    us = {u['login'] for u in usuarios(cur)}
    cur.execute("""SELECT ctrc, ctrb, tem_comprovante, entrega_em, baixa_texto, cardinality(imagens), lido_em,
                          veredito, motivo, conferido_em, situacao_atual, situacao_em, baixa_tipo, recebido_por,
                          erro, imagens, ocorrencias, mobile, captura_v, imagens_info, nfs, sem_xml
                     FROM comprov_cte WHERE ctrc = ANY(%s)""", (ks,))
    out = {r[0]: {'autoria': autoria(r[16], us), 'mobile': r[17], 'captura_v': r[18], 'imagens_info': r[19],
                  'nfs': r[20], 'sem_xml': bool(r[21]) if len(r) > 21 else False,
                  'ctrb': r[1], 'tem_comprovante': r[2], 'entrega_em': r[3].isoformat() if r[3] else None,
                  'baixa_texto': r[4], 'n_imagens': r[5], 'lido_em': r[6].isoformat() if r[6] else None,
                  'veredito': r[7], 'motivo': r[8], 'conferido_em': r[9].isoformat() if r[9] else None,
                  'situacao_atual': r[10], 'situacao_em': r[11].isoformat() if r[11] else None,
                  'baixa_tipo': r[12], 'recebido_por': r[13], 'erro': r[14], 'imagens': list(r[15] or [])}
           for r in cur.fetchall()}
    # o que a IA leu em cada foto (03/12/2026: para revisar a leitura antes de ligar a IA de vez)
    shas = sorted({s for l in out.values() for s in l['imagens']})
    ia = {}
    if shas:
        cur.execute("SELECT sha256, leitura, lida_em FROM comprov_imagem WHERE sha256 = ANY(%s) AND leitura IS NOT NULL",
                    (shas,))
        for sha, l, em in cur.fetchall():
            ia[sha] = _resumo_ia(l if isinstance(l, dict) else json.loads(l), em)
    chegou = {}
    if shas:                                     # 09/12/2026: quando cada foto chegou ao painel (a hora do comprovante)
        cur.execute("SELECT sha256, recebida_em FROM comprov_imagem WHERE sha256 = ANY(%s)", (shas,))
        chegou = {sha: em for sha, em in cur.fetchall() if em}
    for l in out.values():
        l['ia'] = [ia.get(s) for s in l['imagens']]
        l['ia_lidas'] = sum(1 for x in l['ia'] if x)
        ems = [chegou[s] for s in l['imagens'] if s in chegou]
        l['foto_em'] = max(ems).isoformat() if ems else None
    return out


def _resumo_ia(l, em=None):
    """O essencial da leitura da IA de uma foto, para a tela."""
    if l.get('_recusa'):
        return {'recusa': True, 'em': em.isoformat() if em else None}
    num = lambda xs: [str(x.get('numero') or '').strip() for x in xs or [] if str(x.get('numero') or '').strip()]
    sem_n = sum(1 for x in l.get('canhotos_nf') or [] if not str(x.get('numero') or '').strip())
    return {'doc': l.get('documento'), 'ctes': num(l.get('ctes')), 'canhotos': num(l.get('canhotos_nf')),
            'canhotos_sem_n': sem_n, 'codigos': [str(x).strip() for x in l.get('ctrcs_impressos') or [] if str(x).strip()],
            'assinatura': bool(l.get('tem_assinatura')), 'carimbo': bool(l.get('tem_carimbo')),
            'legivel': bool(l.get('legivel')), 'recebedor': (l.get('nome_recebedor') or '')[:60],
            'obs': (l.get('observacao') or '')[:200], 'em': em.isoformat() if em else None,
            # 07/12/2026 (leitura v3): só no manifesto — os CTRC da folha e o nº do MDF-e
            'listados': [str(x).strip() for x in l.get('ctrcs_listados') or [] if str(x).strip()],
            'formularios': num(l.get('formularios_nf')),       # v4: o formulário de entrega do cliente (form_nf)
            # v5 (08/12/2026): recibo de descarga, vale palete, recebimento eletrônico
            'recibos': len(l.get('recibos_descarga') or []), 'vales': [str(v.get('nf_ref') or v.get('numero') or '')
                                                                     for v in l.get('vales_palete') or []],
            'eletronico': bool(l.get('recebimento_eletronico')),
            'mdfe': (l.get('manifesto_numero') or '').strip()[:30], 'mdfe_qtd': (l.get('manifesto_qtd_ctes') or '').strip()[:10]}


# ── a regra aplicada ─────────────────────────────────────────────────────────────────────────────────
def _exige_de(chave, regs):
    r = regs.get(chave)
    return r['exige'] if r and r.get('exige') in EXIGE else PADRAO


def entregue(leitura):
    """Baixado como entregue no SSW: a última ocorrência é "1-MERCADORIA ENTREGUE" ou a 101 traz a frase da baixa
    (a última ocorrência pode ser outra depois da entrega, ex. "6-INFORMACAO COMPLEMENTAR")."""
    return ((leitura.get('situacao_atual') or '').startswith('1-') or bool(leitura.get('baixa_tipo'))
            or bool(leitura.get('entrega_em')))


def status_cte(info, exige, leitura):
    """A situação de UM CT-e, dada a regra do cliente e o que o robô leu."""
    if (info.get('tipo') or '').upper() in SEM_ENTREGA:
        return 'sem_entrega'
    if exige == 'nenhum':
        return 'nao_exige'
    if not leitura:
        return 'sem_leitura'
    # 08/12/2026 (usuário): "se tiver comprovante pode liberar, não precisa da baixa" — foto de ocorrência (sem o link
    # "Comprovante" ativo) e CT-e sem a baixa de entrega no SSW seguem para a conferência da imagem
    if not leitura.get('tem_comprovante') and not leitura.get('n_imagens'):
        if leitura.get('erro') and not leitura.get('situacao_atual'):
            return 'erro_leitura'
        return 'sem_comprovante' if entregue(leitura) else 'nao_entregue'
    if leitura.get('erro') and not leitura.get('n_imagens'):
        return 'erro_leitura'
    # quem lançou (25/11/2026), antes da imagem: baixa pelo app sem o físico ou usuário fora da lista não libera
    a = (leitura.get('autoria') or {}).get('estado')
    if a != 'ok':
        return {'app': 'baixa_app', 'fora': 'autor_fora', 'sem_autor': 'sem_autor'}.get(a, 'sem_ocorrencias')
    v = leitura.get('veredito')
    if v in ('ok', 'ok_ressalva', 'divergente', 'ilegivel', 'canhoto_pendente'):
        return v
    return 'aguardando_ia'


def mdfe_lido(s):
    """O nº do MDF-e como a IA leu no DAMDFE ("002 000020773", "Nº 20773 SÉRIE 2") → '2/20773' (ou '0/20773' sem a
    série). A mesma régua do `pagamentos_ctrb.mdfe_txt`."""
    s = str(s or '').upper()
    m = re.search(r'S[ÉE]RIE\D{0,3}(\d{1,3})', s)
    serie = int(m.group(1)) if m else None
    nums = [g for g in re.findall(r'\d+', re.sub(r'S[ÉE]RIE\D{0,3}\d{1,3}', ' ', s)) if int(g)]
    if not nums:
        return None
    if serie is None and len(nums) >= 2 and len(nums[0]) <= 3:
        serie, nums = int(nums[0]), nums[1:]
    return f'{serie or 0}/{int(max(nums, key=len))}'


def _mesmo_mdfe(lido, do_bi):
    """'2/20773' = '2/20773'; sem a série lida ('0/20773') basta o número."""
    if not lido or not do_bi:
        return False
    s1, n1 = lido.split('/')
    s2, n2 = do_bi.split('/')
    return n1 == n2 and (s1 == '0' or s2 == '0' or s1 == s2)


def manifesto_do_ctrb(c, itens, regs):
    """Regra 4 (07/12/2026): o CTRB tem o seu manifesto (DAMDFE) assinado/carimbado pelo operador logístico entre as
    imagens dos CT-e dele? Só se o CTRB tem CT-e de cliente com `manifesto_vale` E de outro pagador (CIF + FOB). → None ou
    {'mdfe', 'por' ('nº do MDF-e' | 'lista de CTRC'), 'cobre' (CT-e sem pontuação), 'assinado' (onde), 'texto'}."""
    raizes = {i.get('raiz') for i in itens if (i.get('tipo') or '').upper() not in SEM_ENTREGA}
    da_regra = {r for r in raizes if (regs.get(r) or {}).get('manifesto_vale')}
    if not da_regra or not (raizes - da_regra):
        return None                                 # só na carga com CIF e FOB juntos (o cliente da regra + outro)
    codigos = {_doc(i['ctrc']) for i in itens}
    mdfes = c.get('mdfe') or []
    folhas, versos = [], []
    for i in itens:
        l = i.get('leitura') or {}
        autor = (l.get('autoria') or {}).get('estado') == 'ok'
        for r in l.get('ia') or []:
            if not r or r.get('recusa'):
                continue
            assinado = bool(r.get('assinatura') or r.get('carimbo'))
            if r.get('doc') == 'manifesto':
                lido = mdfe_lido(r.get('mdfe'))
                lis = {_doc(x) for x in r.get('listados') or []} - {''}
                bate = lis & codigos
                if any(_mesmo_mdfe(lido, m) for m in mdfes):
                    folhas.append(('nº do MDF-e', lido, bate, assinado, autor))
                elif len(bate) >= MAN_MIN_BATEM and len(bate) >= MAN_MIN_FRACAO * len(lis):
                    folhas.append(('lista de CTRC', lido, bate, assinado, autor))
            elif (r.get('doc') == 'outro' and assinado and not r.get('ctes') and not r.get('canhotos')
                  and not r.get('codigos')):
                versos.append(autor)                # o verso "recebimento pelo operador logístico" (sem nº)
    if not folhas:
        return None
    if any(f[3] for f in folhas):
        onde, autor = 'no DAMDFE', any(f[4] for f in folhas if f[3])
    elif versos:
        onde, autor = 'no verso do operador logístico', any(versos) or any(f[4] for f in folhas)
    else:
        return None                                 # a folha é deste CTRB, mas ninguém assinou nem carimbou
    if not autor:
        return None                                 # lançado por quem não está na lista (a regra de autoria vale)
    por = 'nº do MDF-e' if any(f[0] == 'nº do MDF-e' for f in folhas) else 'lista de CTRC'
    lido = next((f[1] for f in folhas if f[1]), None)
    # um manifesto só no CTRB (o normal): cobre todos os CT-e; mais de um: só os CTRC que apareceram nas folhas
    cobre = codigos if len(c.get('manifestos') or []) <= 1 else {x for f in folhas for x in f[2]}
    num = lido.split('/')[1] if lido else None
    return {'mdfe': num, 'por': por, 'cobre': cobre, 'assinado': onde,
            'texto': f"manifesto{' ' + num if num else ''} assinado/carimbado {onde} "
                     f"({'pelo nº do MDF-e' if por == 'nº do MDF-e' else 'pela lista de CTRC'})"}


def _dm(iso):
    s = str(iso or '')
    return f'{s[8:10]}/{s[5:7]}' if len(s) >= 10 else ''


def estado_cte(i):
    """Um CT-e (item da `situacao`) → (estado, motivo da lista fixa ou None, texto curto)."""
    st, l = i['status'], i.get('leitura') or {}
    mot = (l.get('motivo') or '').strip()
    if st in OK_MANIFESTO:
        return 'ok', 'sem_baixa' if st == 'ok_manifesto_sem_baixa' else None, i.get('manifesto') or STATUS[st][1]
    if st == 'ok':
        return 'ok', 'palete_dispensada' if 'dispensada' in mot else None, mot or STATUS[st][1]
    if st in NAO_COBRA:
        return 'ok', None, STATUS[st][1]
    if st == 'sem_comprovante':
        quando = _dm(l.get('entrega_em') or l.get('situacao_em'))
        return 'nao_chegou', 'sem_foto', f"entregue{' ' + quando if quando else ''}, sem foto no SSW"
    if st == 'nao_entregue':
        sit = re.sub(r'^\d+-', '', l.get('situacao_atual') or '').strip().lower()
        return 'nao_chegou', 'nao_entregue', 'não entregue no SSW' + (f' ({sit})' if sit else '')
    if st == 'baixa_app':
        return 'nao_chegou', 'so_app', 'baixa só pelo app do motorista, sem o físico'
    if st == 'canhoto_pendente' and 'falta o canhoto da NF de palete' in mot:
        return 'incompleto', 'falta_palete', mot
    if st == 'canhoto_pendente' and 'falta o recibo de descarga' in mot:
        return 'incompleto', 'falta_recibo', mot
    if st == 'canhoto_pendente' and 'falta o formulário da NF' in mot:
        return 'incompleto', 'falta_formulario', mot[mot.index('falta o formulário'):]
    if st == 'canhoto_pendente' and mot.startswith('veio só o canhoto da NF de palete'):
        return 'incompleto', 'falta_canhoto', mot
    if st == 'canhoto_pendente':
        m = re.search(r'falta o da NF (.+)$', mot)
        return 'incompleto', 'falta_canhoto', f'falta o canhoto da NF {m.group(1)}' if m else 'falta o canhoto da NF'
    if st == 'divergente':
        b = mot.lower()
        cod = ('falta_dacte' if 'falta o dacte' in b else 'falta_formulario' if 'falta o formulário' in b
               else 'sem_assinatura' if 'sem assinatura nem carimbo' in b
               else 'duvidoso' if 'difere 1 dígito' in b or 'nº cortado' in b else 'doc_errado')
        return 'incompleto', cod, mot or STATUS[st][1]
    if st in ('ok_ressalva', 'ilegivel'):
        return 'incompleto', 'duvidoso', mot or STATUS[st][1]
    if st in ('autor_fora', 'sem_autor'):
        fora = (l.get('autoria') or {}).get('fora') or []
        return 'incompleto', 'fora_lista', (f"lançado por {', '.join(map(str, fora[:3]))} — fora da lista" if fora
                                            else STATUS[st][1])
    t = STATUS.get(st, ('', st))[1]
    return 'processando', None, t[:1].lower() + t[1:]


def situacao(ctrb, pacote, regs, leit, grupos=None):
    """A situação do comprovante de um CTRB: cada CT-e com a regra do cliente, e o resumo."""
    c = pacote['ctrbs'].get(ctrb)
    if not c:
        g = 'fora_bi'
        return {'geral': g, 'nivel': GERAL[g][0], 'texto': 'CTRB ainda fora do 073 do BI — sem a lista de CT-e',
                'ctes': [], 'n': 0, 'exigidos': 0, 'ok': 0, 'faltam': 0,
                'estado': 'processando', 'cods': {}, 'n_ok': 0}
    itens = []
    for ce in c.get('ctes') or []:
        e = pacote['ctes'].get(ce) or {'cte': ce}
        ch = chave_cliente(e.get('cnpj'), e.get('pag'), grupos)
        ex = exige_do_cte(e, regs, grupos)
        lt = leit.get(_doc(e.get('cte') or ce))
        st = status_cte(e, ex, lt)
        if st not in ('sem_entrega', 'nao_exige') and primeira_perna(c, e):
            st = 'primeira_perna'
        itens.append({'ctrc': e.get('cte') or ce, 'serie': e.get('serie'), 'num': e.get('num'), 'nf': e.get('nf'),
                      'tipo': e.get('tipo'), 'cliente': e.get('pag'), 'raiz': ch, 'exige': ex, 'exige_texto': EXIGE[ex],
                      'status': st, 'nivel': STATUS[st][0], 'status_texto': STATUS[st][1], 'leitura': lt,
                      'n_ctrbs': e.get('n_ctrbs') or 1, 'entrega': e.get('d')})
    man = manifesto_do_ctrb(c, itens, regs)
    if man:                                         # regra 4: o manifesto assinado vale para os CT-e dele
        for i in itens:
            if i['status'] in NAO_COBRA or i['status'] == 'ok' or _doc(i['ctrc']) not in man['cobre']:
                continue
            i['status'] = 'ok_manifesto' if entregue(i['leitura'] or {}) else 'ok_manifesto_sem_baixa'
            i['nivel'], i['status_texto'] = STATUS[i['status']]
            i['manifesto'] = man['texto']
    exig = [i for i in itens if i['status'] not in NAO_COBRA]
    cnt = Counter(i['status'] for i in exig)
    falta = cnt['sem_comprovante'] + cnt['nao_entregue'] + cnt['canhoto_pendente'] + cnt['baixa_app']
    n_man, n_sb = cnt['ok_manifesto'] + cnt['ok_manifesto_sem_baixa'], cnt['ok_manifesto_sem_baixa']
    ok = cnt['ok'] + n_man
    if not itens:
        g, txt = 'sem_cte', 'Sem CT-e no manifesto (diária ou sem manifesto) — não há comprovante a cobrar'
    elif not exig and any(i['status'] == 'primeira_perna' for i in itens):
        ents = sorted({i['entrega'] for i in itens if i['status'] == 'primeira_perna' and i['entrega']})
        g, txt = 'nao_exige', ('1ª perna até Uberlândia (agregado): a entrega '
                               + (f"em {', '.join(ents[:3])}{'…' if len(ents) > 3 else ''} " if ents else '')
                               + 'é de outro CTRB — não exige comprovante')
    elif not exig:
        g, txt = 'nao_exige', ('O cliente não exige comprovante' if len({i['raiz'] for i in itens}) == 1
                               else 'Nenhum cliente deste CTRB exige comprovante')
    elif falta:
        ne, cpd, ap = cnt['nao_entregue'], cnt['canhoto_pendente'], cnt['baixa_app']
        extras = ([f"{ne} nem {'entregues' if ne > 1 else 'entregue'} no SSW"] if ne else []) + \
                 ([f"{cpd} com o canhoto da NF pendente"] if cpd else []) + \
                 ([f"{ap} {'baixados' if ap > 1 else 'baixado'} pelo app do motorista, sem o físico"] if ap else [])
        g, txt = 'falta', (f'Falta comprovante em {falta} de {len(exig)} CT-e'
                           + (f" ({'; '.join(extras)})" if extras else ''))
    elif cnt['autor_fora'] or cnt['sem_autor']:
        na = cnt['autor_fora'] + cnt['sem_autor']
        g, txt = 'divergente', (f"{na} de {len(exig)} comprovantes sem lançamento da equipe autorizada "
                                "(usuário fora da lista ou não achado nas ocorrências) — conferir")
    elif cnt['divergente'] or cnt['ilegivel'] or cnt['ok_ressalva']:
        nd, nr = cnt['divergente'] + cnt['ilegivel'], cnt['ok_ressalva']
        partes = ([f"{nd} de {len(exig)} comprovantes não {'batem' if nd > 1 else 'bate'} com o CT-e"] if nd else []) +                  ([f"{nr} de {len(exig)} {'prováveis' if nr > 1 else 'provável'}, com ressalva na leitura"] if nr else [])
        g, txt = 'divergente', '; '.join(partes) + ' — conferir'
    elif cnt['sem_leitura'] or cnt['aguardando_ia'] or cnt['erro_leitura'] or cnt['sem_ocorrencias']:
        g = 'aguardando'
        if cnt['sem_leitura'] == len(exig):
            txt = f"{len(exig)} CT-e {'exigem' if len(exig) > 1 else 'exige'} comprovante — o SSW ainda não foi lido"
        else:
            partes = [f"{cnt['aguardando_ia'] + ok} de {len(exig)} CT-e com comprovante no SSW"]
            if cnt['aguardando_ia']:
                partes.append('falta conferir a imagem')
            if cnt['sem_leitura']:
                partes.append(f"{cnt['sem_leitura']} ainda não lido{'s' if cnt['sem_leitura'] > 1 else ''}")
            if cnt['erro_leitura']:
                partes.append(f"{cnt['erro_leitura']} o robô não conseguiu ler")
            if cnt['sem_ocorrencias']:
                partes.append(f"{cnt['sem_ocorrencias']} falta ler quem lançou")
            txt = ' · '.join(partes)
    else:
        g, txt = 'completo', f'{ok} de {len(exig)} CT-e com comprovante conferido'
        if n_man:
            txt += (f" — {n_man} pelo {man['texto']}"
                    + (f" ({n_sb} sem baixa no SSW)" if n_sb else ''))
    for i in itens:
        i['estado'], i['cod'], i['curto'] = estado_cte(i)
    est = next((e for e in ESTADO_ORDEM if any(i['estado'] == e for i in itens)), 'ok')
    # 08/12/2026: quando entrou no SSW o último comprovante que deixou o CTRB ok (o corte da terça é por essa hora)
    comp_em = max((t for t in (lancado_em(i.get('leitura')) for i in itens if i['estado'] == 'ok') if t), default=None)
    cods = Counter(i['cod'] for i in itens if i['estado'] == est and i['cod'])
    if not itens:                                   # sem CT-e: conferir (não libera)
        est, cods = 'sem_cte', Counter({'manifesto_sem_cte' if c.get('manifestos') else 'sem_manifesto': 1})
    return {'geral': g, 'nivel': GERAL[g][0], 'texto': txt, 'ctes': itens, 'n': len(itens), 'exigidos': len(exig),
            'estado': est, 'cods': dict(cods), 'n_ok': sum(1 for i in itens if i['estado'] == 'ok'), 'comp_em': comp_em,
            'ok': ok, 'faltam': falta, 'regras': sorted({i['exige'] for i in exig}),
            'manifesto': man['texto'] if man else None, 'sem_baixa': n_sb,
            'primeira_perna': sum(1 for i in itens if i['status'] == 'primeira_perna'),
            'emissao': c.get('emissao'), 'pode_sair': pode_sair(c.get('emissao')) if c.get('emissao') else None}


def clientes(pacote, grupos=None):
    """Os clientes que aparecem nos CTRBs pagos (agregado/terceiro) da conferência, na régua do Faturamento:
    raiz do CNPJ no grupo econômico, nome mais frequente por CT-e. Com quantos CT-e, CTRBs e saldos programados."""
    nomes = defaultdict(Counter)
    ctes_de, ctrbs_de = defaultdict(set), defaultdict(set)
    for k, c in pacote['ctrbs'].items():
        if c.get('tipo') == 'FROTA' or not c.get('ativo'):
            continue
        for ce in c.get('ctes') or []:
            e = pacote['ctes'].get(ce)
            if not e:
                continue
            ch = chave_cliente(e.get('cnpj'), e.get('pag'), grupos)
            if not ch:
                continue
            nomes[ch][(e.get('pag') or '').strip() or '(sem nome)'] += 1
            ctes_de[ch].add(ce)
            ctrbs_de[ch].add(k)
    saldo_n, saldo_v = Counter(), Counter()
    for f in pacote['fila']:
        if not saldo_de_terceiro(f, pacote):
            continue
        c = pacote['ctrbs'].get(f['ctrb']) or {}
        chs = {chave_cliente((pacote['ctes'].get(ce) or {}).get('cnpj'), (pacote['ctes'].get(ce) or {}).get('pag'), grupos)
               for ce in c.get('ctes') or []} - {None}
        for ch in chs:
            saldo_n[ch] += 1
            saldo_v[ch] += f['valor']
    return sorted(({'raiz': ch, 'nome': nomes[ch].most_common(1)[0][0], 'ctes': len(ctes_de[ch]),
                    'ctrbs': len(ctrbs_de[ch]), 'saldos': saldo_n[ch], 'saldos_valor': round(saldo_v[ch], 2)}
                   for ch in ctes_de), key=lambda x: -x['ctes'])


def painel(pacote, regs, leit, hist, grupos=None, hoje=None, quinta=None, cl=None, bloq=None, lib=None):
    """A aba Comprovantes: os saldos programados com a situação do comprovante, e as regras por cliente.
    `cl`: o `clientes(pacote, grupos)` já calculado (a rota usa a lista antes para criar os clientes novos)."""
    saldos = []
    for f in pacote['fila']:
        if not saldo_de_terceiro(f, pacote):
            continue
        s = situacao(f['ctrb'], pacote, regs, leit, grupos)
        cli = Counter(i['cliente'] or '—' for i in s['ctes'])
        saldos.append({'ctrb': f['ctrb'], 'valor': f['valor'], 'lote': f.get('lote'), 'venc': f.get('venc'),
                       'data': f.get('data'), 'aprov': f.get('aprov'), 'adiado': f.get('adiado'),
                       'favorecido': f.get('favorecido'), 'tipo': f.get('tipo'), 'o': f.get('o'), 'd': f.get('d'),
                       'lanc': f.get('lanc'), 'geral': s['geral'], 'nivel': s['nivel'], 'texto': s['texto'],
                       'n': s['n'], 'exigidos': s['exigidos'], 'ok': s['ok'], 'faltam': s['faltam'],
                       'regras': s.get('regras') or [], 'clientes': [n for n, _ in cli.most_common(3)],
                       'n_clientes': len(cli), 'primeira_perna': s.get('primeira_perna', 0),
                       'emissao': s.get('emissao'), 'pode_sair': s.get('pode_sair'),
                       # CT-e deste CTRB com alguma foto já lida pela IA (o filtro "Lidos pela IA", 03/12/2026)
                       'ia': sum(1 for i in s['ctes'] if (i.get('leitura') or {}).get('ia_lidas')),
                       # regra dos 7 dias: programado para uma quinta antes da permitida
                       'cedo': bool(f.get('lote') and s.get('pode_sair') and f['lote'] < s['pode_sair']),
                       # 07/12/2026 — o funil da aba nova: o estado do CTRB e os CT-e em uma linha cada
                       'estado': s['estado'], 'cods': s['cods'], 'n_ok': s['n_ok'], 'comp_em': s.get('comp_em'),
                       'bloqueio': (bloq or {}).get(_doc(f['ctrb'])),          # 08/12/2026: bloqueio manual
                       'liberacao': (lib or {}).get(_doc(f['ctrb'])),          # 08/12/2026: liberação manual / 7 dias
                       'ctes': [{'c': i['ctrc'], 'cl': (i.get('cliente') or '')[:40], 'e': i['estado'], 'm': i['cod'],
                                 't': (i['curto'] or '')[:160]} for i in s['ctes']]})
    ordem = {g: i for i, g in enumerate(ORDEM_GERAL)}
    saldos.sort(key=lambda x: (x['lote'] or '0000', ordem[x['geral']], -x['valor']))
    cl = cl if cl is not None else clientes(pacote, grupos)
    ult = {}
    for h in hist:
        ult.setdefault(h['raiz'], h)
    lista = []
    vistos = set()
    for c in cl:
        r = regs.get(c['raiz']) or {}
        vistos.add(c['raiz'])
        lista.append({**c, 'exige': _exige_de(c['raiz'], regs), 'raiz_fmt': raiz_fmt(c['raiz']), 'obs': r.get('obs'),
                      'manifesto_vale': bool(r.get('manifesto_vale')), 'palete': r.get('palete') or 'nao',
                      'palete_local': bool(r.get('palete_local')), 'destino_proprio_cte': bool(r.get('destino_proprio_cte')),
                      'criado_em': r.get('criado_em'), 'criado_por': r.get('criado_por'),
                      'atualizado_em': r.get('atualizado_em'), 'atualizado_por': r.get('atualizado_por'),
                      'ultima': ult.get(c['raiz'])})
    for raiz, r in regs.items():           # regra cadastrada de cliente que não está em CTRB nenhum do período
        if raiz not in vistos:
            lista.append({'raiz': raiz, 'nome': r.get('nome') or raiz_fmt(raiz), 'ctes': 0, 'ctrbs': 0, 'saldos': 0,
                          'saldos_valor': 0, 'exige': r['exige'], 'raiz_fmt': raiz_fmt(raiz), 'obs': r.get('obs'),
                          'manifesto_vale': bool(r.get('manifesto_vale')),
                          'criado_em': r.get('criado_em'), 'criado_por': r.get('criado_por'),
                          'atualizado_em': r.get('atualizado_em'), 'atualizado_por': r.get('atualizado_por'),
                          'ultima': ult.get(raiz)})
    tot_ctes = sum(c['ctes'] for c in lista) or 1
    acum = 0
    for c in lista:
        acum += c['ctes']
        c['pct'] = round(100 * c['ctes'] / tot_ctes, 1)
        c['pct_acum'] = round(100 * acum / tot_ctes, 1)
    lote = [s for s in saldos if s['lote'] and (not hoje or s['lote'] >= hoje) and (not quinta or s['lote'] <= quinta)]
    resumo = {g: {'n': sum(1 for s in lote if s['geral'] == g), 'valor': round(sum(s['valor'] for s in lote if s['geral'] == g), 2)}
              for g in GERAL}
    resumo['lote'] = {'n': len(lote), 'valor': round(sum(s['valor'] for s in lote), 2),
                      'ctes_exigidos': sum(s['exigidos'] for s in lote)}
    resumo['cedo'] = {'n': sum(1 for s in lote if s['cedo']), 'valor': round(sum(s['valor'] for s in lote if s['cedo']), 2)}
    resumo['primeira_perna'] = {'n': sum(1 for s in lote if s['primeira_perna'] and s['geral'] == 'nao_exige'),
                                'valor': round(sum(s['valor'] for s in lote
                                                   if s['primeira_perna'] and s['geral'] == 'nao_exige'), 2)}
    return {'saldos': saldos, 'clientes': lista, 'resumo': resumo, 'exige': EXIGE, 'padrao': PADRAO,
            'estados': ESTADOS, 'motivos': MOTIVOS, 'bloqueio_motivos': BLOQUEIO_MOTIVOS, 'palete': PALETE,
            'liberacao_tipos': LIBERACAO_TIPOS,
            'status': {k: {'nivel': v[0], 'texto': v[1]} for k, v in STATUS.items()},
            'geral': {k: {'nivel': v[0], 'texto': v[1]} for k, v in GERAL.items()},
            'leituras': len(leit), 'robo_ligado': bool(leit),
            'ultima_leitura': max((l['lido_em'] for l in leit.values() if l.get('lido_em')), default=None),
            'conferidos_ia': sum(1 for l in leit.values() if l.get('veredito')),
            'fotos_ia': sum(l.get('ia_lidas') or 0 for l in leit.values()),
            'com_imagem': sum(1 for l in leit.values() if l.get('n_imagens'))}


# ── palete, recibo de descarga e destino (08/12/2026, a planilha COMPROVANTES do usuário) ─────────────────────────
# Por cliente, além da regra `exige`:
#   palete       'nao' | 'canhoto' | 'canhoto_ou_vale' | 'canhoto_vale_ou_contagem' (09/12: ou 1 canhoto a mais que as NFs
#                do CT-e, nº não legível) — a NF de palete que viaja FORA do CT-e vem citada na observação
#                do CT-e (BI); quando citada, exige o canhoto dela (ou o vale palete);
#   palete_local o palete vai DENTRO do CT-e (uma das NFs): a regra é a do local de descarga (`comprov_palete_local`):
#                'fica_canhoto' = canhoto de todas as NFs (como sempre); 'devolve' / 'fica_vale' = o comprovante do
#                palete fica no físico (carimbo de devolução no verso / vale) — aceita o CT-e com UMA NF a menos;
#   destino_proprio_cte  destino com a mesma raiz do pagador (transferência, retorno de pallets) = só o CT-e assinado
#                (com a regra "NF ou CT-e": o DACTE ou os canhotos) e nunca o palete (09/12/2026).
# Recibo de descarga: se houve descarga paga a terceiro (477, evento 5100) para o CT-e, o recibo tem de vir — para
# qualquer cliente que exija comprovante.
PALETE = {'nao': 'Não tem', 'canhoto': 'Canhoto da NF de palete', 'canhoto_ou_vale': 'Canhoto da NF de palete ou vale',
          # 09/12/2026 (Nestlé): o canhoto do palete sem o nº legível — vale se a folha tem um canhoto a mais que as NFs
          'canhoto_vale_ou_contagem': 'Canhoto da NF de palete, vale ou 1 canhoto a mais'}
LOCAL_PALETE = {'fica_canhoto': 'Fica com os pallets: canhoto assinado e carimbado',
                'fica_vale': 'Fica com os pallets: emite vale', 'devolve': 'Devolve os pallets no ato'}


def definir_opcoes(cur, raiz, opcoes, usuario, nome=None):
    """Muda as opções de palete/destino de um cliente, com histórico (uma linha por opção mudada)."""
    raiz = str(raiz or '').strip()
    if not (re.fullmatch(r'\d{8}', raiz) or raiz.startswith('nome::')):
        raise ValueError('Cliente inválido.')
    novo = {}
    if 'palete' in opcoes:
        if opcoes['palete'] not in PALETE:
            raise ValueError('Opção de palete inválida.')
        novo['palete'] = opcoes['palete']
    for k in ('palete_local', 'destino_proprio_cte'):
        if k in opcoes:
            novo[k] = bool(opcoes[k])
    if not novo:
        return False
    cur.execute("SELECT palete, palete_local, destino_proprio_cte FROM comprov_regras WHERE raiz = %s", (raiz,))
    r = cur.fetchone()
    if not r:
        cur.execute("""INSERT INTO comprov_regras (raiz, nome, exige, criado_por, atualizado_em, atualizado_por)
                       VALUES (%s, %s, %s, %s, NOW(), %s)""", (raiz, nome, PADRAO, usuario, usuario))
        r = ('nao', False, False)
    atual = dict(zip(('palete', 'palete_local', 'destino_proprio_cte'), r))
    mud = {k: v for k, v in novo.items() if atual.get(k) != v}
    if not mud:
        return False
    for k, v in mud.items():
        cur.execute(f"UPDATE comprov_regras SET {k} = %s, atualizado_em = NOW(), atualizado_por = %s WHERE raiz = %s",
                    (v, usuario, raiz))
        cur.execute("INSERT INTO comprov_regras_hist (raiz, de, para, obs, usuario) VALUES (%s, %s, %s, %s, %s)",
                    (raiz, f'{k}:{atual.get(k)}', f'{k}:{v}', None, usuario))
    return True


def palete_locais(cur):
    """{CNPJ do local de descarga (14 dígitos): regra} — a planilha de paletes por local de descarga."""
    cur.execute("SELECT cnpj, regra FROM comprov_palete_local")
    return {r[0]: r[1] for r in cur.fetchall()}


def destino_proprio(e, regs, grupos=None):
    """O cliente tem `destino_proprio_cte` e o destinatário deste CT-e tem a mesma raiz do pagador (transferência,
    retorno de pallets)."""
    r = regs.get(chave_cliente(e.get('cnpj'), e.get('pag'), grupos)) or {}
    pag, dest = re.sub(r'\D', '', str(e.get('cnpj') or ''))[:8], str(e.get('dest') or '')[:8]
    return bool(r.get('destino_proprio_cte') and pag and dest
                and (grupos or {}).get(dest, dest) == (grupos or {}).get(pag, pag))


def exige_do_cte(e, regs, grupos=None):
    """A regra que vale para ESTE CT-e: a do cliente pagador; com `destino_proprio_cte`, o CT-e cujo destinatário tem a
    mesma raiz do pagador (transferência, retorno de pallets) só precisa do CT-e assinado — ou, se o cliente aceita
    "NF ou CT-e", o DACTE ou os canhotos (09/12/2026, Nestlé: "canhoto ou DACTE para todas as cargas"). Destino próprio
    nunca cobra o palete (`contexto_conferencia`)."""
    ex = _exige_de(chave_cliente(e.get('cnpj'), e.get('pag'), grupos), regs)
    if ex != 'nenhum' and destino_proprio(e, regs, grupos):
        return ex if ex == 'nf_ou_cte' else 'cte'
    return ex


def contexto_conferencia(e, regs, grupos=None, locais=None):
    """O que a conferência da imagem precisa saber do CT-e além da NF e do DACTE: palete, local de descarga e
    descarga paga. O canhoto do palete é da venda ao cliente: no destino próprio (transferência) não é cobrado."""
    r = regs.get(chave_cliente(e.get('cnpj'), e.get('pag'), grupos)) or {}
    pal = r.get('palete') or 'nao'
    if destino_proprio(e, regs, grupos):
        pal = 'nao'
    return {'palete': pal if pal != 'nao' and e.get('nf_palete') else None,
            'nf_palete': e.get('nf_palete'),
            'local_palete': (locais or {}).get(str(e.get('dest') or '')) if r.get('palete_local') else None,
            'descarga': e.get('descarga')}

# ── bloqueio manual do saldo (08/12/2026) ────────────────────────────────────────────────────────────
# Pedido do usuário: "algum lugar pra eles poderem travar o saldo de forma manual" — e importar os "SALDO BLOQUEADO"
# da planilha manual (o automático não sabia deles e liberava). Por CTRB inteiro; qualquer um com acesso à tela
# bloqueia e desbloqueia, sempre com uma linha de motivo; nada se apaga (o histórico fica). Bloqueado NUNCA conta como
# liberado (a tela põe o CTRB no card "Bloqueado"); o robô e a IA continuam lendo o comprovante dele.
BLOQUEIO_MOTIVOS = {
    'avaria': 'Avaria ou falta na entrega',
    'multa': 'Multa ou infração',
    'documentacao': 'Documentação pendente',
    'desconto': 'Desconto a fazer',
    'planilha': 'Bloqueado na planilha manual',
    'outro': 'Outro',
}


def _ctrb_doc(ctrb):
    d = _doc(ctrb)
    if not re.fullmatch(r'[A-Z]{3}\d{7}', d):
        raise ValueError('CTRB inválido.')
    return d


def bloqueios(cur):
    """Os bloqueios em vigor: {CTRB sem pontuação: {...}}."""
    cur.execute("""SELECT ctrb, motivo, obs, bloqueado_por, bloqueado_em FROM comprov_bloqueio
                    WHERE desbloqueado_em IS NULL""")
    return {r[0]: {'motivo': r[1], 'motivo_texto': BLOQUEIO_MOTIVOS.get(r[1], r[1]), 'obs': r[2], 'por': r[3],
                   'em': r[4].isoformat() if r[4] else None} for r in cur.fetchall()}


def historico_bloqueio(cur, ctrb):
    cur.execute("""SELECT motivo, obs, bloqueado_por, bloqueado_em, desbloqueado_por, desbloqueado_em, desbloqueio_obs
                     FROM comprov_bloqueio WHERE ctrb = %s ORDER BY bloqueado_em DESC, id DESC""", (_ctrb_doc(ctrb),))
    return [{'motivo': r[0], 'motivo_texto': BLOQUEIO_MOTIVOS.get(r[0], r[0]), 'obs': r[1], 'por': r[2],
             'em': r[3].isoformat() if r[3] else None, 'desbloqueado_por': r[4],
             'desbloqueado_em': r[5].isoformat() if r[5] else None, 'desbloqueio_obs': r[6]} for r in cur.fetchall()]


def bloquear(cur, ctrb, motivo, obs, usuario):
    """Bloqueia o saldo do CTRB. → False se já estava bloqueado."""
    d = _ctrb_doc(ctrb)
    if motivo not in BLOQUEIO_MOTIVOS:
        raise ValueError('Escolha o motivo do bloqueio.')
    obs = (obs or '').strip()[:400]
    if not obs:
        raise ValueError('Escreva em uma linha por que o saldo está bloqueado (fica no histórico).')
    cur.execute("SELECT 1 FROM comprov_bloqueio WHERE ctrb = %s AND desbloqueado_em IS NULL", (d,))
    if cur.fetchone():
        return False
    cur.execute("INSERT INTO comprov_bloqueio (ctrb, motivo, obs, bloqueado_por) VALUES (%s, %s, %s, %s)",
                (d, motivo, obs, (usuario or '')[:80] or None))
    return True


def desbloquear(cur, ctrb, obs, usuario):
    """Tira o bloqueio em vigor (o registro fica, com quem desbloqueou e o que foi tratado). → False se não havia."""
    d = _ctrb_doc(ctrb)
    obs = (obs or '').strip()[:400]
    if not obs:
        raise ValueError('Escreva em uma linha o que foi tratado (fica no histórico).')
    cur.execute("""UPDATE comprov_bloqueio SET desbloqueado_por = %s, desbloqueado_em = NOW(), desbloqueio_obs = %s
                    WHERE ctrb = %s AND desbloqueado_em IS NULL""", ((usuario or '')[:80] or None, obs, d))
    return cur.rowcount > 0


# ── liberação manual (08/12/2026) ─────────────────────────────────────────────────────────────────────
# Pedido do usuário: "botão de liberar programação manual para exceções e um botão que possa furar a regra dos 7 dias;
# o liberador escolhe a data; uma flag dá o acesso ao usuário" (aba de permissão `pagamentos_ctrb_liberar`).
# Decisões: a exceção vale para QUALQUER card, inclusive bloqueado; a data vem com a quinta e pode ser outra; depois
# do corte de terça a quinta já fechou — a data mínima passa a ser a quinta seguinte (vale também para os 7 dias).
LIBERACAO_TIPOS = {'manual': 'Liberação manual (exceção)', '7dias': 'Regra dos 7 dias liberada'}
# 09/12/2026 (usuário): "o botão de exceção precisa funcionar até antes da rodada final (as alterações na 475); pode ser
# que travemos depois, mas por enquanto deixa liberado". True = o corte de terça não trava a exceção nem os 7 dias: a
# data mínima é a próxima quinta até a véspera dela (na própria quinta, a seguinte). False = volta a trava do corte.
EXCECAO_APOS_CORTE = True


def agora_brasilia():
    return datetime.now(timezone.utc).astimezone(BRASILIA).replace(tzinfo=None)


def primeira_quinta_aberta(agora=None):
    """A 1ª semana (a quinta dela) que ainda aceita saldo: a atual, se o corte dela não passou; senão a seguinte.
    Com `EXCECAO_APOS_CORTE` (09/12/2026), a atual até a véspera do pagamento; no dia do pagamento, a seguinte.
    18/12/2026: as datas vêm do calendário de pagamento (`calendario_pag`)."""
    agora = agora or agora_brasilia()
    q = cal.semana_atual(agora.date())
    if EXCECAO_APOS_CORTE:
        return q if cal.pagamento(q) > agora.date() else q + timedelta(days=7)
    return q if agora < corte_do_lote(q) else q + timedelta(days=7)


def liberacoes(cur):
    """As liberações em vigor: {CTRB sem pontuação: {'manual': {...}, '7dias': {...}}}."""
    cur.execute("""SELECT ctrb, tipo, data_pgto, obs, liberado_por, liberado_em FROM comprov_liberacao
                    WHERE desfeito_em IS NULL""")
    out = {}
    for r in cur.fetchall():
        out.setdefault(r[0], {})[r[1]] = {'tipo': r[1], 'tipo_texto': LIBERACAO_TIPOS.get(r[1], r[1]),
                                          'data': r[2].isoformat() if r[2] else None, 'obs': r[3], 'por': r[4],
                                          'em': r[5].isoformat() if r[5] else None}
    return out


def historico_liberacao(cur, ctrb):
    cur.execute("""SELECT tipo, data_pgto, obs, liberado_por, liberado_em, desfeito_por, desfeito_em, desfeito_obs
                     FROM comprov_liberacao WHERE ctrb = %s ORDER BY liberado_em DESC, id DESC""", (_ctrb_doc(ctrb),))
    return [{'tipo': r[0], 'tipo_texto': LIBERACAO_TIPOS.get(r[0], r[0]), 'data': r[1].isoformat() if r[1] else None,
             'obs': r[2], 'por': r[3], 'em': r[4].isoformat() if r[4] else None, 'desfeito_por': r[5],
             'desfeito_em': r[6].isoformat() if r[6] else None, 'desfeito_obs': r[7]} for r in cur.fetchall()]


def liberar(cur, ctrb, tipo, data, obs, usuario, agora=None):
    """Libera o saldo do CTRB: 'manual' (na `data`, a partir da 1ª quinta aberta) ou '7dias'. → False se já havia."""
    d = _ctrb_doc(ctrb)
    if tipo not in LIBERACAO_TIPOS:
        raise ValueError('Tipo de liberação inválido.')
    obs = (obs or '').strip()[:400]
    if not obs:
        raise ValueError('Escreva em uma linha por que (fica no histórico).')
    agora = agora or agora_brasilia()
    minimo = primeira_quinta_aberta(agora)
    fechou = minimo > cal.semana_atual(agora.date())     # o corte desta semana passou
    dt = None
    if tipo == 'manual':
        try:
            dt = date.fromisoformat(str(data or '')[:10])
        except ValueError:
            raise ValueError('Escolha a data de pagamento.')
        if cal.quinta_da(dt) < minimo:          # 18/12/2026: a semana da data (o pagamento pode não ser na quinta)
            raise ValueError(f'A data tem de ser a partir de {cal.pagamento(minimo):%d/%m/%Y}'
                             + (' — o corte já passou e o pagamento desta semana fechou.' if fechou else '.'))
    elif fechou:
        raise ValueError('O corte já passou: o saldo já vai para o pagamento da semana seguinte (não há o que furar).')
    cur.execute("SELECT 1 FROM comprov_liberacao WHERE ctrb = %s AND tipo = %s AND desfeito_em IS NULL", (d, tipo))
    if cur.fetchone():
        return False
    cur.execute("""INSERT INTO comprov_liberacao (ctrb, tipo, data_pgto, obs, liberado_por) VALUES (%s, %s, %s, %s, %s)""",
                (d, tipo, dt, obs, (usuario or '')[:80] or None))
    return True


def desfazer_liberacao(cur, ctrb, tipo, obs, usuario):
    """Tira a liberação em vigor (o registro fica, com quem desfez e por quê). → False se não havia."""
    d = _ctrb_doc(ctrb)
    obs = (obs or '').strip()[:400]
    if not obs:
        raise ValueError('Escreva em uma linha por que está desfazendo (fica no histórico).')
    cur.execute("""UPDATE comprov_liberacao SET desfeito_por = %s, desfeito_em = NOW(), desfeito_obs = %s
                    WHERE ctrb = %s AND tipo = %s AND desfeito_em IS NULL""", ((usuario or '')[:80] or None, obs, d, tipo))
    return cur.rowcount > 0

# ── o lote da quinta: corte na terça às 18:00 (08/12/2026) ───────────────────────────────────────────
# Pedido do usuário: "corte às 17 horas de terça — a partir desse horário não aceita mais nenhum saldo". No mesmo dia
# virou 18:00: "pode chegar até as 17 e ficar um tempo pra subir" — o canhoto que chegou até as 17h tem até as 18h
# para ser lançado no SSW; o robô roda às 18:00 (horário de Brasília) e relê tudo o que leu antes do corte.
# O corte é pela HORA EM QUE O COMPROVANTE FOI LANÇADO NO SSW (a ocorrência), não pela hora em que o robô leu
# (usuário, 08/12/2026: "entra canhoto até as 17h; o script que roda depois tem de saber quais entraram antes").
# A lista é gravada na quarta às 08:00 — depois da rodada da noite do robô e da IA; dali em diante o card da quinta
# mostra SÓ essa lista (o que liberar depois vai para a quinta seguinte). Um saldo do lote ainda pode SAIR dele
# (bloqueio, comprovante que deixou de valer) — nunca entrar.
# 09/12/2026 (usuário): "essa última rodada vamos aceitar tudo, porque ela realmente não vai subir mais nada no dia; do
# próximo dia já trava" — o corte vai para o FIM da terça: o que o robô achar na terça (rodadas das 18:00 e 21:00) entra;
# de quarta em diante, a quinta seguinte. A rodada das 18:00 continua relendo tudo o que foi lido antes dela.
# 16/12/2026 (usuário): a das 21:00 também relê tudo — o que a das 18:00 tinha lido só voltava na quarta 12:00 (6 h
# depois), e o canhoto escaneado entre as duas ficava esperando.
CORTE_DIAS_ANTES = 2           # terça
RELEITURAS = ((18, 0), (20, 55))   # as releituras gerais (rodadas das 18:00 e 21:00; 5 min de folga para o relógio do robô)
BRASILIA = timezone(timedelta(hours=-3))
FECHAMENTO_DIAS_ANTES = 1      # quarta
FECHAMENTO_HORA = 8


def _quinta(q):
    return q if isinstance(q, date) else date.fromisoformat(str(q)[:10])


# 18/12/2026: o dia do corte e o da validação vêm do calendário de pagamento (`calendario_pag`): normalmente terça e
# quarta (CORTE_DIAS_ANTES / FECHAMENTO_DIAS_ANTES antes da quinta); numa semana com feriado, os que foram aprovados.
def corte_do_lote(quinta):
    """O corte do lote da semana da `quinta` (date ou ISO): o fim do dia do corte (23:59:59), Brasília (sem fuso)."""
    return datetime.combine(cal.corte(_quinta(quinta)), datetime.max.time()).replace(microsecond=0)


def releitura_do_lote(quinta, agora):
    """A última releitura geral do dia do corte do lote que já começou em `agora` (com fuso): o que foi lido antes dela
    é relido. None antes da primeira."""
    dia = datetime.combine(cal.corte(_quinta(quinta)), datetime.min.time(), tzinfo=BRASILIA)
    return max((r for r in (dia.replace(hour=h, minute=m) for h, m in RELEITURAS) if r <= agora), default=None)


def fechamento_do_lote(quinta):
    """Quando a lista do lote é gravada: o dia da validação às 08:00 (Brasília)."""
    return datetime.combine(cal.validacao(_quinta(quinta)), datetime.min.time()).replace(hour=FECHAMENTO_HORA)


def lancado_em(lt):
    """Quando o comprovante deste CT-e entrou no SSW (horário de Brasília, ISO sem fuso) — a ocorrência da foto, ou o
    scan do link "Comprovante" ("escaneado pelo SSWScan"); sem nenhuma das duas, a hora em que a foto chegou ao painel
    (a mais recente das fotos do CT-e: conservador). None sem foto."""
    if not (lt or {}).get('n_imagens'):
        return None
    ts = []
    info = [i for i in (lt.get('imagens_info') or []) if isinstance(i, dict)]
    for i in info:
        if i.get('origem') == 'ocorrencia' and _quando(i.get('em')):
            ts.append(_quando(i.get('em')))
    if not info or any(i.get('origem') == 'comprovante' for i in info):
        ts += [_quando(l.get('em')) for l in (lt.get('autoria') or {}).get('linhas') or []
               if l.get('tipo') == 'comprovante' and _quando(l.get('em'))]
    if ts:
        a, m, d, h, mi = max(ts)
        return f'{a:04d}-{m:02d}-{d:02d}T{h:02d}:{mi:02d}:00'
    # 09/12/2026: sem hora do SSW, a hora em que a foto CHEGOU ao painel pela 1ª vez (`foto_em`) — a leitura do robô
    # (`lido_em`) muda a cada releitura e empurrava o CT-e para a quinta seguinte. Convertida pelo fuso que vier junto
    # (o banco pode estar em UTC ou não); sem fuso, UTC.
    for campo in ('foto_em', 'lido_em'):
        try:
            t = datetime.fromisoformat(lt[campo])
        except (KeyError, TypeError, ValueError):
            continue
        t = (t if t.tzinfo else t.replace(tzinfo=timezone.utc)).astimezone(BRASILIA)
        return t.strftime('%Y-%m-%dT%H:%M:%S')
    return None


def liberados_do_lote(saldos, quinta, segurados_lanc=()):
    """O que vai para a quinta — a mesma conta do card "Liberado" da tela: comprovante ok, sem bloqueio manual, sem
    caso aberto (o lançamento não está "segurar" na fila), a regra dos 7 dias deixa sair nesta quinta e o comprovante
    foi lançado no SSW até o corte (terça 18:00)."""
    seg, corte, q = set(segurados_lanc or ()), corte_do_lote(quinta).isoformat(), str(quinta)[:10]
    out = []
    for s in saldos:
        lib = s.get('liberacao') or {}
        if 'manual' in lib:                      # 08/12/2026: a exceção entra se a data escolhida é desta semana
            if (lib['manual'] or {}).get('data') and cal.quinta_da(lib['manual']['data']).isoformat() == q:
                out.append(s)
            continue
        if (s.get('estado') == 'ok' and not s.get('bloqueio') and (s.get('lanc') or '') not in seg
                and not (s.get('pode_sair') and s['pode_sair'] > q and '7dias' not in lib)
                and not (s.get('comp_em') and s['comp_em'] > corte)):
            out.append(s)
    return out


# ── a programação na 475 (08/12/2026) ─────────────────────────────────────────────────────────────────
# O robô da 475 (Rizza/ssw_relatorio 475 lote.py) pede ao painel o CARD de cada saldo — o mesmo da tela (`cxEstado` em
# pagamentos-ctrb.html) — e decide com a data de pagamento que a 475 mostra na hora. Regra do usuário (08/12/2026):
# liberado da quinta → a quinta (de qualquer data: "o painel manda"); bloqueado com data vencida → não mexe; o resto
# (bloqueado inclusive) com data antes da quinta seguinte → a quinta seguinte; na quinta seguinte ou depois → não mexe.
def card_do_saldo(s, quinta, segurados_lanc=(), lote_chaves=None, corte=None):
    """'ok' (liberado na quinta) · 'ok7' (liberado só na seguinte: regra dos 7 dias / comprovante lançado no SSW depois
    do corte) · 'bloqueado' · 'segurado' · o estado do comprovante (incompleto, nao_chegou, processando, sem_cte).
    09/12/2026 (usuário): o corte trava o COMPROVANTE que chega depois de terça 18:00, não a lista — regra de cliente
    mudada, releitura da IA ou bloqueio depois do fechamento continuam valendo para a quinta. `lote_chaves` (a lista
    gravada na quarta 08:00) fica só como registro e não decide mais o card."""
    lib = s.get('liberacao') or {}
    if 'manual' in lib:
        return 'manual'                              # 08/12/2026: a exceção passa por cima de tudo
    if s.get('bloqueio'):
        return 'bloqueado'
    if s.get('estado') != 'ok':
        return s.get('estado') or 'processando'
    if (s.get('lanc') or '') in set(segurados_lanc or ()):
        return 'segurado'
    q = str(quinta)[:10]
    if s.get('pode_sair') and s['pode_sair'] > q and '7dias' not in lib:
        return 'ok7'
    if corte and s.get('comp_em') and s['comp_em'] > str(corte):
        return 'ok7'
    return 'ok'


def programacao(saldos, quinta, hoje, segurados_lanc=(), lote=None, corte=None):
    """O que o robô da 475 precisa: as datas e, por saldo da aba Saldos, o lançamento do 477 e o card."""
    q = date.fromisoformat(str(quinta)[:10])
    chaves = (lote or {}).get('chaves') if lote else None

    def data_exc(s):        # a data da exceção, no dia em que a semana dela paga de verdade (18/12/2026)
        d = ((s.get('liberacao') or {}).get('manual') or {}).get('data')
        return cal.pagamento(cal.quinta_da(d)).isoformat() if d else None
    itens = [{'ctrb': s.get('ctrb'), 'lanc': s.get('lanc'), 'valor': s.get('valor'), 'favorecido': s.get('favorecido'),
              'card': card_do_saldo(s, quinta, segurados_lanc, chaves, corte), 'data': data_exc(s)}
             for s in saldos if s.get('lanc')]
    # 18/12/2026: 'quinta' e 'seguinte' para o robô da 475 são as datas REAIS de pagamento (calendário de pagamento) —
    # numa semana de feriado, a quarta 23/12 no lugar da quinta 24/12. O robô não sabe de calendário: grava o que vem.
    return {'hoje': str(hoje)[:10], 'quinta': cal.pagamento(q).isoformat(),
            'seguinte': cal.pagamento(q + timedelta(days=7)).isoformat(), 'semana': q.isoformat(),
            'lote_fechado': bool(lote), 'saldos': itens}


def fechar_lote(cur, quinta, itens, por='automático'):
    """Grava o lote da quinta (uma vez só: o 1º que fechar vale). → True se fechou agora."""
    q = str(quinta)[:10]
    cur.execute("""INSERT INTO comprov_lote_fechamento (quinta, n, valor, por) VALUES (%s, %s, %s, %s)
                   ON CONFLICT (quinta) DO NOTHING""",
                (q, len(itens), round(sum(float(s.get('valor') or 0) for s in itens), 2), por))
    if cur.rowcount != 1:
        return False
    for s in itens:
        cur.execute("""INSERT INTO comprov_lote (quinta, ctrb, lanc, valor) VALUES (%s, %s, %s, %s)
                       ON CONFLICT DO NOTHING""", (q, _doc(s['ctrb']), s.get('lanc') or '', s.get('valor')))
    return True


def lote(cur, quinta):
    """O lote fechado da quinta, ou None se ainda não fechou. `chaves`: 'CTRB sem pontuação|lançamento'."""
    q = str(quinta)[:10]
    cur.execute("SELECT fechado_em, n, valor, por FROM comprov_lote_fechamento WHERE quinta = %s", (q,))
    r = cur.fetchone()
    if not r:
        return None
    cur.execute("SELECT ctrb, lanc FROM comprov_lote WHERE quinta = %s", (q,))
    return {'quinta': q, 'fechado_em': r[0].isoformat() if r[0] else None, 'n': r[1], 'valor': float(r[2] or 0),
            'por': r[3], 'chaves': sorted(f'{c}|{l}' for c, l in cur.fetchall())}

# ── a planilha da aba Saldos (08/12/2026) ────────────────────────────────────────────────────────────
XLSX_MAX_LINHAS = 50000


def planilha_xlsx(abas):
    """[{titulo, colunas: [...], linhas: [[...]]}] → bytes do .xlsx. A tela manda o que está filtrado, já com as
    colunas que ela calcula (estado, a data da programação automática); aqui só se formata. Data ISO (AAAA-MM-DD)
    vira data; número fica número; texto que começa com "=" fica texto (não vira fórmula)."""
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter
    if not isinstance(abas, list) or not 1 <= len(abas) <= 5:
        raise ValueError('Nada para exportar.')
    wb = Workbook()
    wb.remove(wb.active)
    azul = PatternFill('solid', fgColor='1F4E78')
    for a in abas:
        cols, linhas = (a or {}).get('colunas'), (a or {}).get('linhas')
        if not isinstance(cols, list) or not isinstance(linhas, list) or not 1 <= len(cols) <= 40:
            raise ValueError('Planilha em formato inválido.')
        if len(linhas) > XLSX_MAX_LINHAS:
            raise ValueError(f'Linhas demais para uma planilha (máximo {XLSX_MAX_LINHAS}).')
        ws = wb.create_sheet(re.sub(r'[\[\]:*?/\\]', ' ', str(a.get('titulo') or 'Planilha'))[:31])
        larg = [len(str(c)) for c in cols]
        for j, cab in enumerate(cols, start=1):
            c = ws.cell(row=1, column=j, value=str(cab)[:80])
            c.font = Font(bold=True, color='FFFFFF')
            c.fill = azul
        for i, ln in enumerate(linhas, start=2):
            if not isinstance(ln, list):
                raise ValueError('Planilha em formato inválido.')
            for j, v in enumerate(ln[:len(cols)], start=1):
                if isinstance(v, bool) or v is None:
                    v = ('sim' if v else 'não') if isinstance(v, bool) else None
                elif isinstance(v, (int, float)):
                    pass
                else:
                    v = str(v)[:500]
                    if re.fullmatch(r'\d{4}-\d{2}-\d{2}', v):
                        v = date.fromisoformat(v)
                c = ws.cell(row=i, column=j, value=v)
                if isinstance(v, date):
                    c.number_format = 'DD/MM/YYYY'
                elif isinstance(v, (int, float)) and ('R$' in str(cols[j - 1]) or isinstance(v, float)):
                    c.number_format = '#,##0.00'        # coluna de dinheiro: também o valor redondo
                elif isinstance(v, str) and v[:1] in '=+@':
                    c.data_type = 's'
                larg[j - 1] = max(larg[j - 1], min(len(str(v or '')), 60))
        for j, w in enumerate(larg, start=1):
            ws.column_dimensions[get_column_letter(j)].width = max(9, min(w + 2, 62))
        ws.freeze_panes = 'A2'
        if linhas:
            ws.auto_filter.ref = f'A1:{get_column_letter(len(cols))}{len(linhas) + 1}'
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


# ── o botão da 475 no painel (09/12/2026) ─────────────────────────────────────────────────────────────
# Pedido do usuário: "um botão no painel pra rodar a automação das datas; na hora que roda dispara pro servidor da
# empresa". O painel (nuvem) não alcança o SLTBL-10: o `programacao_475_painel.py` de lá pergunta a cada minuto
# (GET /api/comprovantes/robo/475/pedido), roda o `programacao_475.bat` e devolve a saída. Só um pedido por vez; o
# efetivar só com uma simulação OK da última hora (é ela que mostra quanto fica para a quinta) e nada efetivado depois.
P475_TIPOS = ('simular', 'efetivar')
P475_FIM = ('ok', 'parou', 'erro')
P475_FILA_EXPIRA_MIN = 10        # ninguém pegou (servidor desligado / tarefa parada)
P475_RODANDO_EXPIRA_MIN = 60     # pegou e não respondeu
P475_SIMULACAO_VALE_MIN = 60
# 09/12/2026 (usuário): o botão só funciona na quarta-feira — 18/12/2026: no DIA DA VALIDAÇÃO da semana (calendário de
# pagamento): a quarta, ou o dia aprovado numa semana de feriado.
def dia_da_475(agora=None):
    """(hoje é o dia da validação?, o dia da validação da semana atual)."""
    hoje = (agora or agora_brasilia()).date()
    v = cal.validacao(cal.semana_atual(hoje))
    return hoje == v, v


def _p475_limpar(cur):
    cur.execute(f"""UPDATE comprov_475_pedido SET status = 'expirado', fim_em = NOW(),
                           resultado = 'o servidor da empresa não pegou o pedido em {P475_FILA_EXPIRA_MIN} min'
                     WHERE status = 'fila' AND pedido_em < NOW() - INTERVAL '{P475_FILA_EXPIRA_MIN} minutes'""")
    cur.execute(f"""UPDATE comprov_475_pedido SET status = 'erro', fim_em = NOW(),
                           resultado = 'o servidor da empresa não respondeu em {P475_RODANDO_EXPIRA_MIN} min'
                     WHERE status = 'rodando' AND iniciado_em < NOW() - INTERVAL '{P475_RODANDO_EXPIRA_MIN} minutes'""")


def _p475_simulacao_valida(cur):
    """A última simulação OK da última hora, se nenhum efetivar começou depois dela → id ou None."""
    cur.execute(f"""SELECT id FROM comprov_475_pedido WHERE tipo = 'simular' AND status = 'ok'
                       AND fim_em > NOW() - INTERVAL '{P475_SIMULACAO_VALE_MIN} minutes' ORDER BY id DESC LIMIT 1""")
    r = cur.fetchone()
    if not r:
        return None
    cur.execute("""SELECT 1 FROM comprov_475_pedido WHERE tipo = 'efetivar' AND id > %s
                      AND status IN ('fila', 'rodando', 'ok', 'parou', 'erro')""", (r[0],))
    return None if cur.fetchone() else r[0]


def pedir_475(cur, tipo, usuario, agora=None):
    """Põe um pedido na fila → id. ValueError com a explicação quando não pode."""
    if tipo not in P475_TIPOS:
        raise ValueError('Pedido inválido.')
    ok, v = dia_da_475(agora)
    if not ok:
        raise ValueError(f'A 475 pelo painel só roda no dia da validação desta semana ({v:%d/%m}, horário de Brasília).')
    cur.execute('LOCK TABLE comprov_475_pedido IN SHARE ROW EXCLUSIVE MODE')   # dois cliques juntos = um pedido só
    _p475_limpar(cur)
    cur.execute("SELECT tipo, pedido_por FROM comprov_475_pedido WHERE status IN ('fila', 'rodando') LIMIT 1")
    r = cur.fetchone()
    if r:
        raise ValueError(f'Já tem um pedido ({r[0]}, de {r[1] or "alguém"}) na fila ou rodando — espere ele terminar.')
    sim = None
    if tipo == 'efetivar':
        sim = _p475_simulacao_valida(cur)
        if not sim:
            raise ValueError(f'Rode a simulação antes: o efetivar só vale com uma simulação OK dos últimos '
                             f'{P475_SIMULACAO_VALE_MIN} min, sem nada efetivado depois dela.')
    cur.execute("""INSERT INTO comprov_475_pedido (tipo, pedido_por, simulacao_id) VALUES (%s, %s, %s) RETURNING id""",
                (tipo, (usuario or '')[:80] or None, sim))
    return cur.fetchone()[0]


def proximo_475(cur, maquina=None):
    """O robô pergunta: marca que o servidor está vivo e pega o pedido mais antigo da fila (→ {'id', 'tipo'} ou None)."""
    cur.execute("""INSERT INTO comprov_475_robo (id, visto_em, maquina) VALUES (1, NOW(), %s)
                   ON CONFLICT (id) DO UPDATE SET visto_em = NOW(), maquina = EXCLUDED.maquina""", ((maquina or '')[:60],))
    _p475_limpar(cur)
    cur.execute("""UPDATE comprov_475_pedido SET status = 'rodando', iniciado_em = NOW()
                    WHERE id = (SELECT id FROM comprov_475_pedido WHERE status = 'fila' ORDER BY id LIMIT 1
                                FOR UPDATE SKIP LOCKED)
                RETURNING id, tipo""")
    r = cur.fetchone()
    return {'id': r[0], 'tipo': r[1]} if r else None


def concluir_475(cur, pid, status, resultado=None, resumo=None, saida=None):
    """O robô devolve o fim do pedido. → False se o pedido não estava rodando (expirado, por exemplo)."""
    if status not in P475_FIM:
        raise ValueError('Status inválido.')
    if resumo is not None and not isinstance(resumo, dict):
        raise ValueError('Resumo inválido.')
    cur.execute("""UPDATE comprov_475_pedido SET status = %s, fim_em = NOW(), resultado = %s, resumo = %s, saida = %s
                    WHERE id = %s AND status = 'rodando'""",
                (status, str(resultado or '')[:400] or None,
                 json.dumps(resumo, ensure_ascii=False) if resumo is not None else None,
                 str(saida or '')[-200000:] or None, int(pid)))
    return cur.rowcount > 0


def estado_475(cur, n=8, agora=None):
    """Para a tela: os últimos pedidos, quando o servidor da empresa perguntou pela última vez e se pode efetivar."""
    _p475_limpar(cur)
    dia_ok, dia_val = dia_da_475(agora)
    cur.execute("""SELECT id, tipo, pedido_por, pedido_em, simulacao_id, status, iniciado_em, fim_em, resultado, resumo
                     FROM comprov_475_pedido ORDER BY id DESC LIMIT %s""", (n,))
    iso = lambda t: t.isoformat() if t else None
    pedidos = [{'id': r[0], 'tipo': r[1], 'por': r[2], 'em': iso(r[3]), 'simulacao_id': r[4], 'status': r[5],
                'iniciado_em': iso(r[6]), 'fim_em': iso(r[7]), 'resultado': r[8], 'resumo': r[9]} for r in cur.fetchall()]
    cur.execute("SELECT visto_em, maquina FROM comprov_475_robo WHERE id = 1")
    v = cur.fetchone()
    return {'pedidos': pedidos, 'robo_visto_em': iso(v[0]) if v else None, 'maquina': v[1] if v else None,
            'simulacao_valida': _p475_simulacao_valida(cur), 'dia_ok': dia_ok, 'dia_validacao': dia_val.isoformat()}


def saida_475(cur, pid):
    cur.execute("SELECT saida FROM comprov_475_pedido WHERE id = %s", (int(pid),))
    r = cur.fetchone()
    return r[0] if r else None
