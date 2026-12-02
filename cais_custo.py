# -*- coding: utf-8 -*-
"""CAIS — preço do diesel pela nota fiscal e conferência das cobranças dos agregados (aba `cais`, 01/12/2026).

DOIS CAIS. A bomba interna tem dois pontos no SGA: `CALAN` (Uberlândia, desde jan/26) e `CAVAP` (São José dos
Campos, desde abr/26). Cada um usa o preço da PRÓPRIA nota (decisão do Gabriel, 01/12/2026).

PREÇO PELA NOTA. Calculado NO SERVIDOR (SLTBL-10), pelo `cais_postgres.py` a cada carga do CAIS: tabela
`cais_precos`, uma linha por entrada no tanque = valor da mesma NF no 477 (evento 5407 — PETROBRAS DISTRIBUIDORA
em Uberlândia, VIBRA ENERGIA em São José) ÷ litros da entrada no CAIS. O painel só lê a tabela pronta (pedido do
Gabriel, 01/12: não pesar o BI com a conta). O preço vale a partir do dia da entrada até a entrada seguinte do
mesmo ponto. NF que entrou no CAIS e ainda não foi lançada no 477 = "nota pendente": segue o preço anterior até
ela chegar. Sem a `cais_precos` no BI, cai no reserva: nota do 477 pela data de emissão (quantidade lida do
histórico "001 - QUANTIDADE - produto"), CAVAP = fornecedor de São José dos Campos, o resto CALAN (a tela avisa).

ARLA = R$ 3,47/L fixo (informado pelo Gabriel). AGREGADO = preço da nota + R$ 0,20/L no diesel.

FROTA. A partir de nov/26 (`NF_DESDE`) o custo do diesel do CAIS na aba Veículos sai daqui (litros do CAIS ×
preço da nota) e o lote manual da bomba (linhas sem cartão da abastecimentos_valecard) deixa de contar. Antes de
nov/26 nada muda.

AGREGADOS. São cobrados no 455: documento "SUBC REC FORM LISO" contra quem paga, `observacao` = "COBRANCA REF.
ABASTECIMENTO NO CAIS DIA dd/mm, MOT … / PLACA - litros", valor no `valor_frete`. A observação NÃO é cortada (a
vírgula no fim é o separador de linhas do SSW) — é texto livre, cada um digita de um jeito. Quem paga muitas
vezes não é o dono da placa no 046 (a transportadora paga pelo caminhão do sócio), então o pagador de cada placa
sai das próprias cobranças que citam a placa (mapa "aprendido"), e o Gabriel pode confirmar ou trocar na tela.
Casamento cobrança × abastecimento, em passes: (1) litros da observação, mesmo pagador e placa; (2) placa do
texto, qualquer pagador; (3) só litros, qualquer agregado; (4) total de 2 a 4 abastecimentos que somam os
litros; (5) cobrança sem litros no texto: pelo valor (±4%). Janela: abastecimento até 45 dias antes da cobrança.
Ago–nov/26: 88% dos litros casados (nov: 96%).

Motor puro (`montar`); `registrar(app, ...)` liga as rotas; `custo_frota(...)` é usado pelo server.py.
"""
import bisect
import re
import threading
import time
import unicodedata
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from itertools import combinations

import placas as pl

ARLA_PRECO = 3.47
ACRESCIMO_AGREGADO = 0.20
NF_DESDE = '2026-11'                 # frota: preço pela nota a partir deste mês
INICIO = date(2026, 1, 1)            # o CAIS começa em jan/26
JANELA_DIAS = 45                     # abastecimento até N dias antes da cobrança
TOL_LITROS = 1.0
TOL_SOMA_LITROS = 1.5
TOL_VALOR = 0.04
MUNICIPIOS_CAVAP = {'SAO JOSE DOS CAMPOS'}

T477 = "'public consulta_despesas_477'"
CA = "'public vw_cais_abastecimentos'"
CP = "'public cais_precos'"
C455 = "'public conhecimentos_emitidos'"
V45 = "'public veiculos_045'"
PV = "'public proprietarios_046_veiculos'"
P46 = "'public proprietarios_046'"

RE_HIST = re.compile(r'^\s*\d+\s*-\s*([\d.,]+)\s*-\s*(.+)$')
RE_PLACA = re.compile(r'\b([A-Z]{3})\s?-?\s?(\d[A-Z0-9]\d{2})\b')


# ───────────────────────────── utilidades ─────────────────────────────
def _f(v):
    try:
        return float(v) if v not in (None, '') else 0.0
    except (TypeError, ValueError):
        return 0.0


def _dt(v):
    if not v:
        return None
    if isinstance(v, datetime):
        return v
    if isinstance(v, date):
        return datetime(v.year, v.month, v.day)
    try:
        return datetime.fromisoformat(str(v).replace('Z', '')[:19])
    except ValueError:
        return None


def _nome(s):
    s = unicodedata.normalize('NFKD', str(s or '')).encode('ascii', 'ignore').decode().upper()
    return ' '.join(s.split())


def _dig(s):
    return re.sub(r'\D', '', str(s or ''))


def _num(s):
    s = str(s or '').strip()
    if ',' in s:
        s = s.replace('.', '').replace(',', '.')
    return _f(s)


def _mes(d):
    return f'{d:%Y-%m}'


def _arla(prod):
    return 'ARLA' in str(prod or '').upper()


# ───────────────────────────── consultas ─────────────────────────────
def consultas(desde=INICIO):
    d = f'DATE({desde.year},{desde.month},{desde.day})'
    return {
        'notas': (f"EVALUATE SELECTCOLUMNS(FILTER({T477}, {T477}[evento]=\"5407\"), \"nf\",{T477}[nfiscal],"
                  f"\"forn\",{T477}[nome_fornecedor],\"mun\",{T477}[municipio_fornecedor],\"hist\",{T477}[historico_despesa],"
                  f"\"nota\",{T477}[vlr_nota],\"emissao\",{T477}[emissao])"),
        'precos': (f"EVALUATE SELECTCOLUMNS({CP}, \"ponto\",{CP}[ponto],\"dt\",{CP}[data_entrada],"
                   f"\"nf\",{CP}[nota_fiscal],\"litros\",{CP}[litros],\"prod\",{CP}[produto],\"valor\",{CP}[valor_nota],"
                   f"\"rl\",{CP}[preco_litro],\"forn\",{CP}[fornecedor],\"mun\",{CP}[municipio],\"sit\",{CP}[situacao])"),
        'saidas': (f"EVALUATE SELECTCOLUMNS(FILTER({CA}, {CA}[data] >= {d}), \"ponto\",{CA}[ponto],"
                   f"\"dt\",{CA}[data_ocorrencia],\"placa\",{CA}[placa],\"litros\",{CA}[litros],\"prod\",{CA}[produto],"
                   f"\"mot\",{CA}[motorista],\"num\",{CA}[num_abastecimento])"),
        'cobrancas': (f"EVALUATE SELECTCOLUMNS(FILTER({C455}, {C455}[data_emissao] >= {d} && "
                      f"SEARCH(\"CAIS\",{C455}[observacao],1,0) > 0), \"doc\",{C455}[serie_numero_ctrc],"
                      f"\"data\",{C455}[data_emissao],\"pag_doc\",{C455}[cnpj_pagador],\"pag\",{C455}[cliente_pagador],"
                      f"\"valor\",{C455}[valor_frete],\"obs\",{C455}[observacao],\"tipo\",{C455}[tipo_documento])"),
        'v45': f"EVALUATE SELECTCOLUMNS({V45}, \"placa\",{V45}[placa],\"rel\",{V45}[relacionamento],\"tipo\",{V45}[tipo])",
        'dono': f"EVALUATE SELECTCOLUMNS({PV}, \"placa\",{PV}[placa],\"doc\",{PV}[cnpj_cpf])",
        'nomes': f"EVALUATE SELECTCOLUMNS({P46}, \"doc\",{P46}[cnpj_cpf],\"nome\",{P46}[nome_contratado])",
    }


# ───────────────────────────── preço pela nota ─────────────────────────────
def ler_notas(rows):
    """NF do 477 (evento 5407) → {nf: {...}}. Quantidade e produto saem do histórico."""
    out = {}
    for r in rows:
        m = RE_HIST.match(str(r.get('hist') or ''))
        if not m:
            continue
        qtd, valor = _num(m.group(1)), _f(r.get('nota'))
        nf = str(r.get('nf') or '').strip().lstrip('0')
        if not nf or qtd <= 0 or valor <= 0 or nf in out:
            continue
        out[nf] = {'nf': nf, 'qtd': qtd, 'valor': round(valor, 2), 'rl': valor / qtd, 'produto': m.group(2).strip(),
                   'forn': r.get('forn'), 'mun': _nome(r.get('mun')), 'emissao': _dt(r.get('emissao'))}
    return out


def tabela_precos(notas, precos):
    """{ponto: [linha ordenada por data]} + pendentes + fonte.

    `precos` = linhas da `cais_precos` (calculada no servidor). None quando a tabela não está no BI: aí usa o
    reserva pelas notas do 477 (`notas`)."""
    tab, pend = defaultdict(list), []
    if precos is not None:
        fonte = 'servidor'
        for e in sorted(precos, key=lambda e: str(e.get('dt'))):
            if _arla(e.get('prod')):
                continue
            nf, d = str(e.get('nf') or '').strip(), _dt(e.get('dt'))
            if not nf or not d:
                continue
            if str(e.get('sit') or '') != 'ok' or not _f(e.get('rl')):
                pend.append({'ponto': e.get('ponto'), 'data': f'{d:%Y-%m-%d}', 'nf': nf, 'litros': _f(e.get('litros'))})
                continue
            tab[e.get('ponto')].append({'data': d.date(), 'rl': _f(e.get('rl')), 'nf': nf, 'litros': _f(e.get('litros')),
                                        'valor': round(_f(e.get('valor')), 2), 'forn': e.get('forn'),
                                        'mun': _nome(e.get('mun')), 'fonte': 'servidor'})
    else:
        fonte = '477'
        for n in sorted(notas.values(), key=lambda n: n['emissao'] or datetime.min):
            forn = _nome(n['forn'])
            if 'DIESEL' not in n['produto'].upper() or not ('PETROBRAS' in forn or 'VIBRA' in forn) or not n['emissao']:
                continue
            ponto = 'CAVAP' if n['mun'] in MUNICIPIOS_CAVAP else 'CALAN'
            tab[ponto].append({'data': n['emissao'].date(), 'rl': n['rl'], 'nf': n['nf'], 'litros': n['qtd'],
                               'valor': n['valor'], 'forn': n['forn'], 'mun': n['mun'], 'qtd_477': n['qtd'], 'fonte': '477'})
    for lst in tab.values():
        lst.sort(key=lambda x: x['data'])
    return dict(tab), pend, fonte


def preco_nf(tab, ponto, d):
    """Preço de diesel da nota vigente no ponto na data (a última entrada até o dia). (R$/L, linha) ou (None, None)."""
    lst = tab.get(ponto) or tab.get('CALAN') or []
    if not lst:
        return None, None
    i = bisect.bisect_right([x['data'] for x in lst], d) - 1
    x = lst[max(i, 0)]
    return x['rl'], x


def preco(tab, ponto, d, prod, agregado=False):
    if _arla(prod):
        return ARLA_PRECO, None
    rl, x = preco_nf(tab, ponto, d)
    if rl is None:
        return None, None
    return rl + (ACRESCIMO_AGREGADO if agregado else 0.0), x


def ler_saidas(rows):
    out = []
    for i, r in enumerate(rows):
        d = _dt(r.get('dt'))
        lt = _f(r.get('litros'))
        if not d or lt <= 0:
            continue
        out.append({'i': i, 'ponto': r.get('ponto'), 'dt': d, 'placa': pl.mercosul(r.get('placa')),
                    'placa_cais': r.get('placa'), 'litros': lt, 'prod': 'ARLA' if _arla(r.get('prod')) else 'DIESEL',
                    'mot': r.get('mot'), 'num': r.get('num')})
    return out


def custo_frota(saidas, tab, meses, placas=None):
    """Custo do CAIS pela nota, por placa, nos meses ≥ NF_DESDE. {placa: {diesel, litros, arla, litros_arla, linhas}}."""
    meses = {m for m in meses if m >= NF_DESDE}
    out = {}
    for s in saidas:
        m = _mes(s['dt'])
        if m not in meses or (placas is not None and s['placa'] not in placas):
            continue
        rl, x = preco(tab, s['ponto'], s['dt'].date(), s['prod'])
        if rl is None:
            continue
        d = out.setdefault(s['placa'], {'diesel': 0.0, 'litros': 0.0, 'arla': 0.0, 'litros_arla': 0.0, 'linhas': []})
        v = s['litros'] * rl
        if s['prod'] == 'ARLA':
            d['arla'] += v; d['litros_arla'] += s['litros']
        else:
            d['diesel'] += v; d['litros'] += s['litros']
        d['linhas'].append({'data': f"{s['dt']:%Y-%m-%dT%H:%M:%S}", 'posto': f"CAIS {s['ponto']}"
                            + (f" · NF {x['nf']}" if x else ' · ARLA preço fixo'),
                            'cidade': None, 'uf': None, 'produto': 'ARLA 32' if s['prod'] == 'ARLA' else 'DIESEL (CAIS)',
                            'litros': round(s['litros'], 2), 'vunit': round(rl, 4), 'valor': round(v, 2),
                            'hodometro': None, 'motorista': s['mot']})
    return out


# ───────────────────────────── agregados × 455 ─────────────────────────────
def ler_obs(obs):
    """Placas e (produto, litros) da observação da cobrança. O resto (datas, R$, preço "X 6,19") é descartado."""
    o = ' '.join(str(obs or '').upper().split())
    placas = [pl.mercosul(a + b) for a, b in RE_PLACA.findall(o)]
    s = RE_PLACA.sub(' ', o)
    s = re.sub(r'R\$\s*[\d.,]+', ' ', s)
    s = re.sub(r'\bX\s*\d+[.,]\d+', ' ', s)
    s = re.sub(r'\b\d{1,2}(?:\s*(?:-|E)\s*\d{1,2})*\s*/\s*\d{1,2}(?:/\d{2,4})?\b', ' ', s)
    s = re.sub(r'\bDIA\s+\d{1,2}\s*-\s*\d{1,2}\b', ' ', s)
    itens = []
    for m in re.finditer(r'(ARLA|DIESEL)?\s*(?<![\d,.])(\d{1,4}(?:[.,]\d{1,2})?)(?![\d/])', s):
        v = _num(m.group(2))
        if v < 20 or v > 2000:
            continue
        ctx = s[max(0, m.start() - 12):m.start()]
        itens.append(('ARLA' if (m.group(1) == 'ARLA' or 'ARLA' in ctx[-8:]) else 'DIESEL', v))
    return list(dict.fromkeys(placas)), itens


def conciliar(saidas, cobr_rows, v45_rows, dono_rows, nome_rows, tab, confirmados=None):
    confirmados = confirmados or {}
    # O 045 tem uma linha por grafia (antiga e Mercosul) e às vezes com relacionamento diferente (a antiga como
    # CARRETEIRO e a Mercosul como FROTA): vale a grafia EXATA que o CAIS gravou; só sem ela, a do veículo.
    rel_exata = {pl.limpar(r.get('placa')): str(r.get('rel') or '').upper() for r in v45_rows}
    rel = {pl.mercosul(r.get('placa')): str(r.get('rel') or '').upper() for r in v45_rows}
    dono = {pl.mercosul(r.get('placa')): _dig(r.get('doc')) for r in dono_rows}
    nomes = {_dig(r.get('doc')): r.get('nome') for r in nome_rows}

    docs = []
    for r in cobr_rows:
        d = _dt(r.get('data'))
        if not d:
            continue
        placas, itens = ler_obs(r.get('obs'))
        pag = _dig(r.get('pag_doc'))
        nomes.setdefault(pag, r.get('pag'))
        docs.append({'doc': r.get('doc'), 'data': d, 'pag': pag, 'pag_nome': r.get('pag'), 'valor': _f(r.get('valor')),
                     'obs': ' '.join(str(r.get('obs') or '').split()).rstrip(','), 'placas': placas, 'itens': itens,
                     'usados': []})

    cont = defaultdict(Counter)
    for d in docs:
        for p in set(d['placas']):
            cont[p][d['pag']] += 1
    aprendido = {p: c.most_common(1)[0][0] for p, c in cont.items()}

    abast = []
    for s in saidas:
        p = s['placa']
        cl = rel_exata.get(pl.limpar(s['placa_cais'])) or rel.get(p)
        if cl == 'FROTA':
            continue
        if cl != 'CARRETEIRO' and p not in aprendido and p not in confirmados:
            continue
        if p in confirmados:
            pag, fonte = confirmados[p]['doc'], 'confirmado'
        elif p in aprendido:
            pag, fonte = aprendido[p], 'aprendido'
        else:
            pag, fonte = dono.get(p), ('046' if p in dono else None)
        rl, x = preco(tab, s['ponto'], s['dt'].date(), s['prod'], agregado=True)
        abast.append({**s, 'pag': pag, 'fonte_pag': fonte, 'preco': rl, 'nf': x['nf'] if x else None,
                      'devido': round(s['litros'] * rl, 2) if rl else None, 'doc': None, 'como': None})

    def dentro(d, a):
        return -1 <= (d['data'] - a['dt']).days <= JANELA_DIAS

    def marcar(d, lst, como):
        for a in lst:
            a['doc'], a['como'] = d['doc'], como
            d['usados'].append(a['i'])

    def casar_litros(d, cands, exigir_placa, como):
        """Cada item (produto, litros) ainda não casado da cobrança → 1 abastecimento com os mesmos litros."""
        for k, (prod, v) in enumerate(d['itens']):
            if k in d['ok']:
                continue
            best = None
            for a in cands:
                if a['doc'] or a['prod'] != prod or abs(a['litros'] - v) > TOL_LITROS or not dentro(d, a):
                    continue
                if exigir_placa and d['placas'] and a['placa'] not in d['placas']:
                    continue
                if best is None or abs((d['data'] - a['dt']).days) < abs((d['data'] - best['dt']).days):
                    best = a
            if best:
                marcar(d, [best], como)
                d['ok'].add(k)

    def casar_soma(d, cands, erro, tol, como):
        """2 a 4 abastecimentos livres na janela cuja soma bate (o mais curto primeiro)."""
        livres = [a for a in cands if not a['doc'] and dentro(d, a)][:14]
        for n in range(2, 5):
            for comb in combinations(livres, n):
                if abs(erro(comb)) <= tol(comb):
                    marcar(d, comb, como)
                    return True
        return False

    por_pag, por_placa = defaultdict(list), defaultdict(list)
    for a in abast:
        por_pag[a['pag']].append(a)
        por_placa[a['placa']].append(a)
    for d in docs:
        d['ok'] = set()
    pendente = lambda d: len(d['ok']) < len(d['itens'])
    da_placa = lambda d: [a for p in d['placas'] for a in por_placa.get(p, [])] if d['placas'] else por_pag.get(d['pag'], [])

    for d in docs:                                                        # 1 mesmo pagador
        casar_litros(d, por_pag.get(d['pag'], []), True, 'litros')
    for d in docs:                                                        # 2 placa do texto
        if pendente(d) and d['placas']:
            casar_litros(d, da_placa(d), True, 'placa')
    for d in docs:                                                        # 3 só litros
        if pendente(d):
            casar_litros(d, abast, False, 'só litros')
    for d in docs:                                                        # 4 soma de vários
        for k, (prod, v) in enumerate(d['itens']):
            if k in d['ok']:
                continue
            if casar_soma(d, [a for a in da_placa(d) if a['prod'] == prod],
                          lambda c, v=v: sum(a['litros'] for a in c) - v, lambda c: TOL_SOMA_LITROS, 'soma de litros'):
                d['ok'].add(k)
    for d in docs:                                                        # 5
        if d['itens'] or d['usados'] or d['valor'] <= 0:
            continue
        cands = da_placa(d)
        erro = lambda c, d=d: sum((a['devido'] or 0) for a in c) - d['valor']
        um = [a for a in cands if not a['doc'] and dentro(d, a) and a['devido'] and abs(erro([a])) <= TOL_VALOR * d['valor']]
        if um:
            marcar(d, um[:1], 'valor')
        else:
            casar_soma(d, cands, erro, lambda c, d=d: TOL_VALOR * d['valor'], 'valor')

    # valor cobrado de cada abastecimento: a cobrança repartida pelo devido dos que ela cobre
    por_doc = defaultdict(list)
    for a in abast:
        if a['doc']:
            por_doc[a['doc']].append(a)
    for d in docs:
        lst = por_doc.get(d['doc'], [])
        base = sum((a['devido'] or 0) for a in lst)
        for a in lst:
            a['cobrado'] = round(d['valor'] * (a['devido'] or 0) / base, 2) if base else round(d['valor'] / len(lst), 2)
        d['devido'] = round(base, 2)
        d['status'] = ('sem abastecimento' if not lst else
                       'parcial' if d['itens'] and len(d['ok']) < len(d['itens']) else 'casada')

    mapa = []
    for p in sorted(set(aprendido) | set(confirmados) | {a['placa'] for a in abast}):
        c = cont.get(p, Counter())
        mapa.append({'placa': p, 'aprendido': aprendido.get(p), 'aprendido_nome': nomes.get(aprendido.get(p)),
                     'vezes': c.most_common(1)[0][1] if c else 0,
                     'outros': [{'doc': k, 'nome': nomes.get(k), 'vezes': n} for k, n in c.most_common()[1:4]],
                     'confirmado': confirmados.get(p), 'dono_046': dono.get(p), 'dono_046_nome': nomes.get(dono.get(p)),
                     'rel': rel.get(p)})

    def j_ab(a):
        return {'data': f"{a['dt']:%Y-%m-%dT%H:%M}", 'mes': _mes(a['dt']), 'ponto': a['ponto'], 'placa': a['placa'],
                'motorista': a['mot'], 'prod': a['prod'], 'litros': round(a['litros'], 2),
                'preco': round(a['preco'], 4) if a['preco'] else None, 'nf': a['nf'], 'devido': a['devido'],
                'pag': a['pag'], 'pag_nome': nomes.get(a['pag']), 'fonte_pag': a['fonte_pag'],
                'doc': a['doc'], 'como': a['como'], 'cobrado': a.get('cobrado')}

    def j_doc(d):
        return {'doc': d['doc'], 'data': f"{d['data']:%Y-%m-%d}", 'mes': _mes(d['data']), 'pag': d['pag'],
                'pag_nome': d['pag_nome'], 'valor': round(d['valor'], 2), 'obs': d['obs'], 'placas': d['placas'],
                'itens': d['itens'], 'n_abast': len(por_doc.get(d['doc'], [])), 'devido': d['devido'], 'status': d['status']}

    return {'abastecimentos': [j_ab(a) for a in sorted(abast, key=lambda a: a['dt'])],
            'cobrancas': [j_doc(d) for d in sorted(docs, key=lambda d: d['data'])],
            'mapa': mapa}


# ───────────────────────────── montagem ─────────────────────────────
def montar(r, confirmados=None):
    """`r` = linhas das `consultas()` (precos = None se a cais_precos não está no BI)."""
    notas = ler_notas(r['notas'])
    tab, pend, fonte = tabela_precos(notas, r.get('precos'))
    saidas = ler_saidas(r['saidas'])
    ag = conciliar(saidas, r['cobrancas'], r['v45'], r['dono'], r['nomes'], tab, confirmados)
    hoje = date.today()
    vig = {}
    for p, lst in tab.items():
        x = lst[-1]
        vig[p] = {'rl': round(x['rl'], 4), 'agregado': round(x['rl'] + ACRESCIMO_AGREGADO, 4), 'nf': x['nf'],
                  'desde': f"{x['data']:%Y-%m-%d}", 'forn': x['forn'], 'mun': x['mun']}
    saidas_mes = defaultdict(lambda: defaultdict(float))
    for s in saidas:
        saidas_mes[_mes(s['dt'])][s['ponto']] += s['litros']
    # frota pela nota (o mesmo que a aba Veículos usa a partir de NF_DESDE): grafia exata do CAIS no 045
    rel_exata = {pl.limpar(x.get('placa')): str(x.get('rel') or '').upper() for x in r['v45']}
    rel_m = {pl.mercosul(x.get('placa')): str(x.get('rel') or '').upper() for x in r['v45']}
    frota = {s['placa'] for s in saidas if (rel_exata.get(pl.limpar(s['placa_cais'])) or rel_m.get(s['placa'])) == 'FROTA'}
    frota_mes = {}
    for m in sorted({_mes(s['dt']) for s in saidas}):
        if m < NF_DESDE:
            continue
        cf = custo_frota(saidas, tab, [m], frota)
        frota_mes[m] = {'placas': len(cf), 'litros': round(sum(c['litros'] for c in cf.values())),
                        'diesel': round(sum(c['diesel'] for c in cf.values()), 2),
                        'litros_arla': round(sum(c['litros_arla'] for c in cf.values())),
                        'arla': round(sum(c['arla'] for c in cf.values()), 2)}
    meses = sorted({_mes(s['dt']) for s in saidas} | {d['mes'] for d in ag['cobrancas']})
    return {'ok': True, 'gerado': f'{datetime.now():%Y-%m-%d %H:%M}', 'fonte_preco': fonte,
            'parametros': {'arla': ARLA_PRECO, 'acrescimo_agregado': ACRESCIMO_AGREGADO, 'nf_desde': NF_DESDE,
                           'janela_dias': JANELA_DIAS},
            'vigente': vig, 'pendentes': pend,
            'precos': {p: [{**x, 'data': f"{x['data']:%Y-%m-%d}", 'rl': round(x['rl'], 4)} for x in lst]
                       for p, lst in tab.items()},
            'litros_mes': {m: {k: round(v) for k, v in d.items()} for m, d in saidas_mes.items()},
            'frota_mes': frota_mes,
            'meses': [m for m in meses if m <= _mes(hoje)], **ag}


# ───────────────────────────── banco (mapa confirmado) ─────────────────────────────
DDL = """
CREATE TABLE IF NOT EXISTS cais_placa_pagador (
    placa         TEXT PRIMARY KEY,
    pagador_doc   TEXT NOT NULL,
    pagador_nome  TEXT,
    quem          TEXT,
    quando        TIMESTAMP NOT NULL DEFAULT now()
)
"""
_DDL_OK = False


def _garantir(conn):
    global _DDL_OK
    if _DDL_OK:
        return
    import ddl_seguro
    with conn.cursor() as cur:
        ddl_seguro.garantir(cur, DDL)
    conn.commit()
    _DDL_OK = True


def confirmados(get_db):
    conn = get_db()
    try:
        _garantir(conn)
        with conn.cursor() as cur:
            cur.execute('SELECT placa, pagador_doc, pagador_nome, quem, quando FROM cais_placa_pagador')
            return {p: {'doc': d, 'nome': n, 'quem': q, 'quando': f'{w:%Y-%m-%d %H:%M}' if w else None}
                    for p, d, n, q, w in cur.fetchall()}
    finally:
        conn.close()


# ───────────────────────────── rotas ─────────────────────────────
_CACHE, _TRAVA, _TTL = {}, threading.Lock(), 600


def _cache(chave, gerar, ttl=_TTL):
    with _TRAVA:
        e = _CACHE.get(chave)
        if e and time.time() - e[0] < ttl:
            return e[1]
    v = gerar()
    with _TRAVA:
        _CACHE[chave] = (time.time(), v)
    return v


def linhas_bi(dax_rows):
    """Busca as linhas no BI (10 min de cache). O preço vem pronto da `cais_precos` (calculada no servidor);
    só se ela ainda não estiver no BI é que as notas do 477 são consultadas (reserva)."""
    def gerar():
        q = consultas()
        r = {k: dax_rows(v) for k, v in q.items() if k not in ('precos', 'notas')}
        try:
            r['precos'], r['notas'] = dax_rows(q['precos']), []
        except Exception:
            r['precos'], r['notas'] = None, dax_rows(q['notas'])
        return r
    return _cache('bi', gerar)


def tabela_e_saidas(dax_rows):
    """Para o server.py (aba Veículos): (tabela de preços, saídas do CAIS)."""
    def gerar():
        r = linhas_bi(dax_rows)
        tab, _, _ = tabela_precos(ler_notas(r['notas']), r.get('precos'))
        return tab, ler_saidas(r['saidas'])
    return _cache('tab', gerar)


def registrar(app, page_required, dax_rows, get_db):
    from flask import jsonify, request, send_from_directory, session

    @app.route('/cais')
    @page_required('cais')
    def cais_page():
        return send_from_directory('.', 'cais.html')

    @app.route('/api/cais')
    @page_required('cais')
    def api_cais():
        try:
            conf = confirmados(get_db)
            return jsonify(montar(linhas_bi(dax_rows), conf))
        except Exception as e:
            return jsonify({'ok': False, 'error': str(e)}), 500

    @app.route('/api/cais/mapa', methods=['POST'])
    @page_required('cais')
    def api_cais_mapa():
        b = request.get_json(silent=True) or {}
        placa = pl.mercosul(b.get('placa'))
        doc = _dig(b.get('pagador_doc'))
        if not placa:
            return jsonify({'ok': False, 'error': 'placa vazia'}), 400
        quem = session.get('nome') or str(session.get('user_id') or '')
        conn = get_db()
        try:
            _garantir(conn)
            with conn.cursor() as cur:
                if b.get('remover'):
                    cur.execute('DELETE FROM cais_placa_pagador WHERE placa = %s', (placa,))
                else:
                    if not doc:
                        return jsonify({'ok': False, 'error': 'informe o pagador'}), 400
                    cur.execute("""INSERT INTO cais_placa_pagador (placa, pagador_doc, pagador_nome, quem, quando)
                                   VALUES (%s, %s, %s, %s, now())
                                   ON CONFLICT (placa) DO UPDATE SET pagador_doc = EXCLUDED.pagador_doc,
                                     pagador_nome = EXCLUDED.pagador_nome, quem = EXCLUDED.quem, quando = now()""",
                                (placa, doc, b.get('pagador_nome'), quem))
            conn.commit()
        finally:
            conn.close()
        return jsonify({'ok': True})
