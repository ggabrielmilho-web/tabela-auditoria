# -*- coding: utf-8 -*-
"""Checklist do rastreador dos CAVALOS — aba /embarques/checklist e aviso no WhatsApp (30/12/2026).

O PEDIDO. Uma lista FIXA de cavalos e trucks (frota + agregados) com o vencimento do checklist da Insignia em três
faróis: verde = em dia, laranja = vence nos próximos 10 dias, vermelho = vencido; e um aviso no WhatsApp 2 dias antes.
Só o cavalo: a carreta não entra (decisão do Gabriel, 30/12/2026).

A LISTA (`checklist_cavalos`) não depende de o caminhão estar rodando. Entra placa por três portas:
    planilha   o botão Importar: a relação da frota (coluna TIPO: só CAVALO e TRUCK) e a dos agregados (coluna CAVALO)
    manifesto  placa nova de Frota ou Agregado num manifesto emitido desde CHECKLIST_DESDE (`embarques_sm`, da fita)
    manual     o botão Adicionar
Quem é REMOVIDO na tela não volta sozinho, nem por manifesto nem por planilha — só pelo Adicionar.
O CPF da planilha dos agregados não é lido.

O FAROL conta dias de CALENDÁRIO (Brasília) até a validade. "Vencido ou nunca feito" também é vermelho: é o que a
Insignia responde (ER0061) quando não há checklist em dia, e aí não se pergunta a data — em veículo que nunca teve
checklist a pergunta pode ABRIR um pedido lá (ver `insignia.checklist`).

CHAVES (nascem desligadas; sem elas a tela funciona pelo botão Atualizar):
    CHECKLIST_AUTO=true           consulta sozinho a cada CHECKLIST_INTERVALO_MIN (60)
    CHECKLIST_ENVIO=true          manda o WhatsApp (UAZAPI_URL / UAZAPI_TOKEN, as mesmas do PGR e do CIOT)
    CHECKLIST_UAZAPI_TO           destinatário(s), separados por vírgula
    CHECKLIST_HORARIO             08:00-18:00 (Brasília)
    CHECKLIST_DIAS_LARANJA=10     CHECKLIST_DIAS_AVISO=2     CHECKLIST_DESDE=2026-12-30
Cada checklist é avisado UMA vez; renovou (número ou validade novos), o próximo vencimento avisa de novo.
"""
import io
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone

import requests

import insignia
import placas as pl

BRT = timedelta(hours=3)
DIAS_LARANJA = int(os.getenv('CHECKLIST_DIAS_LARANJA', '10'))
DIAS_AVISO = int(os.getenv('CHECKLIST_DIAS_AVISO', '2'))
DESDE = os.getenv('CHECKLIST_DESDE', '2026-12-30')
INTERVALO_MIN = int(os.getenv('CHECKLIST_INTERVALO_MIN', '60'))
HORARIO = os.getenv('CHECKLIST_HORARIO', '08:00-18:00')
UAZAPI_URL = (os.getenv('UAZAPI_URL', '') or '').rstrip('/')
UAZAPI_TOKEN = os.getenv('UAZAPI_TOKEN', '') or ''
DESTINATARIOS = os.getenv('CHECKLIST_UAZAPI_TO', '') or ''
ENVIO_ATIVO = os.getenv('CHECKLIST_ENVIO', 'false').strip().lower() == 'true'
INTERVALO_ENVIO_SEG = 60
VINCULOS = ('Frota', 'Agregado')
_RE_PLACA = re.compile(r'[A-Z]{3}[0-9][A-Z0-9][0-9]{2}')

DDL = """
CREATE TABLE IF NOT EXISTS checklist_cavalos (
    placa_chave     VARCHAR(10) PRIMARY KEY,     -- Mercosul, só para comparar (placas.mercosul)
    placa           VARCHAR(10) NOT NULL,        -- a que se mostra
    placa_gr        VARCHAR(10),                 -- a grafia do cadastro da Insignia, quando é a outra
    vinculo         VARCHAR(10) NOT NULL,        -- Frota / Agregado
    motorista       VARCHAR(120),
    origem          VARCHAR(10) NOT NULL,        -- planilha / manifesto / manual
    incluido_em     TIMESTAMP NOT NULL,          -- UTC, como todos os carimbos daqui
    incluido_por    VARCHAR(120),
    removido_em     TIMESTAMP,
    removido_por    VARCHAR(120),
    ult_manifesto   VARCHAR(24),
    ult_manifesto_dia DATE,
    situacao        VARCHAR(16),                 -- lido / sem_valido / nao_encontrado (insignia.checklist)
    numero          BIGINT,
    status          VARCHAR(60),
    validade        TIMESTAMP,
    itens           TEXT,
    consultado_em   TIMESTAMP,                   -- última consulta que DEU CERTO
    erro            VARCHAR(300),                -- da última tentativa; limpo quando dá certo
    avisado_chave   VARCHAR(60),                 -- numero|validade já avisados
    avisado_em      TIMESTAMP
);
CREATE TABLE IF NOT EXISTS checklist_cavalos_log (
    id      BIGSERIAL PRIMARY KEY,
    em      TIMESTAMP NOT NULL,
    autor   VARCHAR(120) NOT NULL,
    placa   VARCHAR(10) NOT NULL,
    acao    VARCHAR(20) NOT NULL,
    detalhe TEXT
);
"""
_DDL_FEITO = False
_RODANDO = threading.Lock()
_DE_NOVO = threading.Event()      # chegou placa (outra planilha, Adicionar) com uma rodada em curso
_ULTIMA = {'inicio': None, 'fim': None, 'erro': None}


def _agora():
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)


def ligado():
    return os.getenv('CHECKLIST_AUTO', 'false').strip().lower() == 'true'


def garantir(conn):
    """DDL uma vez por processo (a lição de 22/10: DDL em laço trava as leituras)."""
    global _DDL_FEITO
    if _DDL_FEITO:
        return
    with conn.cursor() as cur:
        cur.execute("SET LOCAL lock_timeout = '3s'")
        cur.execute(DDL)
    conn.commit()
    _DDL_FEITO = True


# ── o farol (puro) ──────────────────────────────────────────────────────────────

def farol(situacao, validade_utc, agora_utc):
    """→ (farol, dias). farol: ok / vencendo / vencido / sem_dado; dias de calendário em Brasília até a validade."""
    if situacao == 'sem_valido':
        return 'vencido', None
    if situacao != 'lido' or validade_utc is None:
        return 'sem_dado', None
    dias = ((validade_utc - BRT).date() - (agora_utc - BRT).date()).days
    if validade_utc <= agora_utc:
        return 'vencido', dias
    return ('vencendo' if dias <= DIAS_LARANJA else 'ok'), dias


# ── a lista ─────────────────────────────────────────────────────────────────────

def _log(cur, autor, placa, acao, detalhe=None):
    cur.execute("INSERT INTO checklist_cavalos_log (em, autor, placa, acao, detalhe) VALUES (%s,%s,%s,%s,%s)",
                (_agora(), (autor or 'sistema')[:120], placa, acao, detalhe))


def incluir(cur, placa, vinculo, motorista, origem, por, devolver=False):
    """→ 'nova', 'ja_tinha', 'removida' (estava removida e ficou) ou 'devolvida' (só com `devolver`)."""
    placa = pl.limpar(placa)
    if not _RE_PLACA.fullmatch(placa):
        raise ValueError(f'placa inválida: {placa or "(vazia)"}')
    if vinculo not in VINCULOS:
        raise ValueError('vínculo deve ser Frota ou Agregado')
    chave, motorista = pl.mercosul(placa), (' '.join((motorista or '').split())[:120] or None)
    cur.execute("""INSERT INTO checklist_cavalos (placa_chave, placa, vinculo, motorista, origem, incluido_em, incluido_por)
                   VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (placa_chave) DO NOTHING""",
                (chave, placa, vinculo, motorista, origem, _agora(), (por or 'sistema')[:120]))
    if cur.rowcount:
        _log(cur, por, placa, 'incluiu', f'{origem} · {vinculo}')
        return 'nova'
    cur.execute("SELECT placa, removido_em IS NOT NULL FROM checklist_cavalos WHERE placa_chave = %s FOR UPDATE", (chave,))
    atual, removida = cur.fetchone()
    if removida and not devolver:
        return 'removida'
    if removida:
        cur.execute("""UPDATE checklist_cavalos SET removido_em = NULL, removido_por = NULL, vinculo = %s,
                         motorista = COALESCE(%s, motorista) WHERE placa_chave = %s""", (vinculo, motorista, chave))
        _log(cur, por, atual, 'devolveu', vinculo)
        return 'devolvida'
    return 'ja_tinha'


def remover(cur, placa, por):
    cur.execute("""UPDATE checklist_cavalos SET removido_em = %s, removido_por = %s
                    WHERE placa_chave = %s AND removido_em IS NULL RETURNING placa""",
                (_agora(), (por or '')[:120], pl.mercosul(placa)))
    r = cur.fetchone()
    if r:
        _log(cur, por, r[0], 'removeu')
    return bool(r)


def ler_planilha(conteudo):
    """O .xlsx da frota ou dos agregados → ([{placa, vinculo, motorista}], [problemas], ignoradas).

    A linha do cabeçalho é a primeira com PLACA ou CAVALO. CHECKLIST (opcional) = o nº do último checklist na Insignia:
    prova que a placa tem histórico, e aí o vencido já entra com a data. Com coluna TIPO, só CAVALO e TRUCK entram (carreta, carro
    de passeio e empilhadeira ficam em `ignoradas`). Sem coluna VINCULO, é Frota."""
    import openpyxl
    try:
        wb = openpyxl.load_workbook(io.BytesIO(conteudo), read_only=True, data_only=True)
    except Exception:
        raise ValueError('Não consegui abrir o arquivo — mande a planilha em .xlsx.')
    out, prob, ignoradas, achou = {}, [], 0, False
    for ws in wb.worksheets:
        col = None
        for n, linha in enumerate(ws.iter_rows(values_only=True), 1):
            v = [str(c).strip() if c is not None else '' for c in linha]
            if col is None:
                nomes = [x.upper().replace('Í', 'I') for x in v]
                if n > 20:
                    break
                if 'PLACA' in nomes or 'CAVALO' in nomes:
                    achou, col = True, {k: nomes.index(k) for k in ('PLACA', 'CAVALO', 'TIPO', 'VINCULO', 'MOTORISTA', 'CHECKLIST') if k in nomes}
                continue
            def c(k):
                return v[col[k]] if k in col and col[k] < len(v) else ''
            placa = pl.limpar(c('CAVALO') or c('PLACA'))
            if not placa:
                continue
            if 'TIPO' in col and c('TIPO').upper() not in ('CAVALO', 'TRUCK', 'CAVALO TRUCADO'):
                ignoradas += 1
                continue
            vinc = 'Frota' if 'VINCULO' not in col else {'AGR': 'Agregado', 'FRO': 'Frota'}.get(c('VINCULO').upper()[:3])
            if not _RE_PLACA.fullmatch(placa):
                prob.append(f'linha {n}: "{placa[:12]}" não é placa')
            elif not vinc:
                prob.append(f'linha {n}: {placa} com vínculo "{c("VINCULO")[:20]}" (só Frota e Agregado entram)')
            else:
                out.setdefault(pl.mercosul(placa), {'placa': placa, 'vinculo': vinc, 'motorista': c('MOTORISTA'),
                                                    'checklist': int(c('CHECKLIST')) if c('CHECKLIST').isdigit() else None})
    if not achou:
        raise ValueError('Não achei a coluna PLACA ou CAVALO na planilha.')
    return list(out.values()), prob, ignoradas


def importar(cur, linhas, por):
    cont = {'nova': 0, 'ja_tinha': 0, 'removida': 0}
    for l in linhas:
        cont[incluir(cur, l['placa'], l['vinculo'], l['motorista'], 'planilha', por)] += 1
        if l.get('checklist'):
            cur.execute("UPDATE checklist_cavalos SET numero = %s WHERE placa_chave = %s AND numero IS NULL",
                        (l['checklist'], pl.mercosul(l['placa'])))
    return cont


def sincronizar_manifestos(cur):
    """Placa nova de Frota/Agregado vira fixa; quem já está na lista ganha o último manifesto e o motorista dele."""
    cur.execute("SELECT to_regclass('embarques_sm') IS NOT NULL")
    if not cur.fetchone()[0]:
        return []
    cur.execute("""SELECT cavalo, tipo, motorista, manifesto_exibir, data_emissao FROM embarques_sm
                    WHERE sumiu_em IS NULL AND COALESCE(cavalo, '') <> '' AND data_emissao IS NOT NULL
                    ORDER BY data_emissao, manifesto_exibir""")
    ult = {}
    for cav, tipo, mot, man, dia in cur.fetchall():
        ult[pl.mercosul(cav)] = (cav, tipo, mot, man, dia)
    desde, novas = date.fromisoformat(DESDE), []
    for chave, (cav, tipo, mot, man, dia) in ult.items():
        if tipo in VINCULOS and dia >= desde and _RE_PLACA.fullmatch(pl.limpar(cav)):
            if incluir(cur, cav, tipo, mot, 'manifesto', f'manifesto {man}') == 'nova':
                novas.append(pl.limpar(cav))
        cur.execute("""UPDATE checklist_cavalos SET ult_manifesto = %s, ult_manifesto_dia = %s, motorista = COALESCE(%s, motorista)
                        WHERE placa_chave = %s AND (ult_manifesto_dia IS NULL OR ult_manifesto_dia <= %s)
                          AND ult_manifesto IS DISTINCT FROM %s""",
                    (man, dia, (mot or '').strip()[:120] or None, chave, dia, man))
    return novas


# ── a consulta ──────────────────────────────────────────────────────────────────

def _consultar(item):
    """Uma placa na Insignia. Não achou na grafia da lista → tenta a outra (antiga × Mercosul), só no pré-cheque."""
    placa, placa_gr, numero = item
    try:
        usar = placa_gr or placa
        r = insignia.checklist(usar, tem_historico=bool(numero))
        if r['situacao'] == 'nao_encontrado':
            for g in sorted(set(pl.grafias(placa)) - {pl.limpar(usar)}):
                r2 = insignia.checklist(g)
                if r2['situacao'] != 'nao_encontrado':
                    return placa, g, r2, None
        return placa, placa_gr, r, None
    except Exception as e:                              # noqa: BLE001 — uma placa não derruba a rodada
        return placa, placa_gr, None, f'{e.__class__.__name__}: {e}'[:300]


def consultar(conn, placa=None, so_pendentes=False):
    """Consulta a lista toda (ou uma placa, ou só as nunca consultadas) e grava. Falha de uma placa mantém o dado
    anterior e registra o erro."""
    with conn.cursor() as cur:
        cur.execute("SELECT placa, placa_gr, numero FROM checklist_cavalos WHERE removido_em IS NULL"
                    + (" AND placa_chave = %s" if placa else '')
                    + (" AND consultado_em IS NULL AND erro IS NULL" if so_pendentes else '') + " ORDER BY placa", (pl.mercosul(placa),) if placa else None)
        itens = cur.fetchall()
    conn.commit()                                        # sem transação aberta enquanto a API responde
    with ThreadPoolExecutor(2) as ex:          # a GR limita requisições simultâneas (EA0020) e a coleta também usa
        res = list(ex.map(_consultar, itens))
    agora, erros = _agora(), 0
    with conn.cursor() as cur:
        for p, gr, r, erro in res:
            chave = pl.mercosul(p)
            if erro:
                erros += 1
                cur.execute("UPDATE checklist_cavalos SET erro = %s WHERE placa_chave = %s", (erro, chave))
                continue
            cur.execute("""UPDATE checklist_cavalos SET placa_gr = %s, situacao = %s, numero = %s, status = %s, validade = %s,
                             itens = %s, consultado_em = %s, erro = NULL WHERE placa_chave = %s""",
                        (gr, r['situacao'], r['numero'], r['status'][:60] or None,
                         r['validade'] + BRT if r['validade'] else None, ' · '.join(r['itens']) or None, agora, chave))
    conn.commit()
    return {'placas': len(itens), 'erros': erros, 'em': agora}


# ── o aviso ─────────────────────────────────────────────────────────────────────

def _numeros():
    nums = [re.sub(r'\D', '', x) for x in DESTINATARIOS.split(',')]
    return [n if n.startswith('55') else '55' + n for n in nums if n]


def _no_horario(agora_brt):
    ini, fim = [datetime.strptime(x.strip(), '%H:%M').time() for x in HORARIO.split('-')]
    return ini <= agora_brt.time() <= fim


def _enviar_texto(numero, texto):
    try:
        r = requests.post(f'{UAZAPI_URL}/send/text', json={'number': numero, 'text': texto},
                          headers={'token': UAZAPI_TOKEN, 'Content-Type': 'application/json'}, timeout=30)
        if r.status_code in (200, 201):
            return True
        print(f'⚠️  Checklist: UazAPI HTTP {r.status_code} — {r.text[:200]}')
    except Exception as e:                              # noqa: BLE001
        print(f'⚠️  Checklist: UazAPI exceção: {e}')
    return False


def a_avisar(cur, agora, consultado_desde):
    """Os que vencem em até DIAS_AVISO dias e ainda não foram avisados — só com dado desta rodada (dado velho poderia
    avisar um checklist já renovado)."""
    cur.execute("""SELECT placa, vinculo, motorista, numero, validade, situacao FROM checklist_cavalos
                    WHERE removido_em IS NULL AND situacao = 'lido' AND erro IS NULL AND consultado_em >= %s
                      AND avisado_chave IS DISTINCT FROM (numero::text || '|' || to_char(validade, 'YYYY-MM-DD HH24:MI'))
                    ORDER BY validade, placa""", (consultado_desde,))
    out = []
    for placa, vinc, mot, num, val, sit in cur.fetchall():
        f, dias = farol(sit, val, agora)
        if f in ('ok', 'vencendo') and dias <= DIAS_AVISO:
            out.append({'placa': placa, 'vinculo': vinc, 'motorista': mot, 'numero': num, 'validade': val, 'dias': dias})
    return out


def mensagem(itens):
    quando = lambda d: 'hoje' if d == 0 else 'amanhã' if d == 1 else f'em {d} dias'   # noqa: E731
    linhas = [f"• *{i['placa']}* ({i['vinculo']}) — vence {quando(i['dias'])}, {i['validade'] - BRT:%d/%m às %H:%M}"
              + (f"\n   {i['motorista']}" if i['motorista'] else '') for i in itens]
    n = len(itens)
    return (f"🟠 *Checklist do rastreador vencendo* — {n} cavalo{'s' if n > 1 else ''}\n\n" + '\n'.join(linhas)
            + '\n\nSolicitar o novo checklist na Insignia antes do vencimento.')


def avisar(conn, consultado_desde):
    agora = _agora()
    if not (ENVIO_ATIVO and UAZAPI_URL and UAZAPI_TOKEN and _numeros()) or not _no_horario(agora - BRT):
        return 0
    with conn.cursor() as cur:
        itens = a_avisar(cur, agora, consultado_desde)
        conn.commit()
        if not itens:
            return 0
        texto, foi = mensagem(itens), False
        for i, numero in enumerate(_numeros()):
            if i:
                time.sleep(INTERVALO_ENVIO_SEG)
            foi = _enviar_texto(numero, texto) or foi
        if not foi:
            return 0
        for i in itens:
            cur.execute("UPDATE checklist_cavalos SET avisado_chave = %s, avisado_em = %s WHERE placa_chave = %s",
                        (f"{i['numero']}|{i['validade']:%Y-%m-%d %H:%M}", agora, pl.mercosul(i['placa'])))
            _log(cur, 'sistema', i['placa'], 'avisou', f"checklist {i['numero']}, vence {i['validade'] - BRT:%d/%m/%Y %H:%M}")
    conn.commit()
    return len(itens)


# ── rodada, laço e leitura da tela ──────────────────────────────────────────────

def rodada(get_db, com_aviso=False):
    """Manifestos → consulta → aviso. Uma por vez no processo (o botão e o laço não se atropelam); quem chega no meio
    só avisa que há placa nova, e a rodada em curso a consulta antes de acabar."""
    if not _RODANDO.acquire(blocking=False):
        _DE_NOVO.set()
        return None
    _DE_NOVO.clear()
    ini = _agora()
    _ULTIMA.update(inicio=ini, erro=None)
    conn = None
    try:
        conn = get_db()
        garantir(conn)
        with conn.cursor() as cur:
            novas = sincronizar_manifestos(cur)
        conn.commit()
        r = consultar(conn)
        while _DE_NOVO.is_set():
            _DE_NOVO.clear()
            r2 = consultar(conn, so_pendentes=True)
            r['placas'], r['erros'] = r['placas'] + r2['placas'], r['erros'] + r2['erros']
        r['novas'], r['avisados'] = novas, avisar(conn, ini) if com_aviso else 0
        return r
    except Exception as e:
        _ULTIMA['erro'] = str(e)[:200]
        raise
    finally:
        _ULTIMA['fim'] = _agora()
        if conn is not None:
            conn.close()
        _RODANDO.release()


def rodando():
    return _RODANDO.locked()


def loop():
    from server import get_db
    while True:
        try:
            r = rodada(get_db, com_aviso=True)
            if r and (r['novas'] or r['erros'] or r['avisados']):
                print(f"🔧 Checklist: {r['placas']} cavalos, {r['erros']} com erro, {r['avisados']} avisado(s)"
                      + (f", novas pelo manifesto: {', '.join(r['novas'])}" if r['novas'] else ''))
        except Exception as e:                          # noqa: BLE001 — a próxima rodada tenta de novo
            print(f'⚠️  Checklist: falha na rodada: {e}')
        time.sleep(INTERVALO_MIN * 60)


def listar(cur):
    agora = _agora()
    cur.execute("""SELECT placa, placa_gr, vinculo, motorista, origem, incluido_em, incluido_por, removido_em, removido_por,
                          ult_manifesto, ult_manifesto_dia, situacao, numero, status, validade, itens, consultado_em, erro, avisado_em
                     FROM checklist_cavalos""")
    cols = [d[0] for d in cur.description]
    ativas, removidas = [], []
    for row in cur.fetchall():
        l = dict(zip(cols, row))
        l['farol'], l['dias'] = farol(l['situacao'], l['validade'], agora)
        dest = removidas if l['removido_em'] else ativas
        dest.append({k: (v.isoformat() + ('Z' if isinstance(v, datetime) else '') if isinstance(v, date) else v)
                     for k, v in l.items()})
    ordem = {'vencido': 0, 'vencendo': 1, 'sem_dado': 2, 'ok': 3}
    ativas.sort(key=lambda l: (ordem[l['farol']], l['validade'] or '', l['placa']))
    removidas.sort(key=lambda l: l['placa'])
    ult = max((l['consultado_em'] for l in ativas if l['consultado_em']), default=None)
    return {'linhas': ativas, 'removidas': removidas, 'atualizado_em': ult, 'rodando': rodando(), 'erro': _ULTIMA['erro'],
            'dias_laranja': DIAS_LARANJA, 'dias_aviso': DIAS_AVISO, 'auto': ligado(), 'intervalo_min': INTERVALO_MIN,
            'aviso_ligado': bool(ligado() and ENVIO_ATIVO and UAZAPI_URL and UAZAPI_TOKEN and _numeros())}
