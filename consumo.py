# -*- coding: utf-8 -*-
"""CONSUMO — km/L da frota pelo hodômetro (aba `consumo`, 01/12/2026).

DE ONDE VEM. Dois hodômetros: o da bomba interna (CAIS, `public vw_cais_abastecimentos`, carregada pelo
robô do SGA/siga.br.com.br no SLTBL-10) e o do cartão ValeCard (`public abastecimentos_valecard`, só as
linhas COM cartão). As linhas SEM cartão da abastecimentos_valecard são o lote manual da bomba — o mesmo
diesel do CAIS, com R$ mas quase sem hodômetro — e ficam fora do km/L (contariam duas vezes).

PREÇO DO DIESEL (29/12/2026, pedido da Rizza; `precos`). R$/L = Σ R$ ÷ Σ litros. Até out/26 = a
abastecimentos_valecard inteira (cartão + lote manual). A partir de nov/26 (`cais_custo.NF_DESDE`) o CAIS
entra pelo preço da NOTA e o lote sai — a mesma virada da aba Veículos. A visão "Preço do diesel" lista os
postos por estado e no mapa: a média do ESTADO é só dos postos (cartão); o CAIS aparece à parte, por ser
bomba própria. Só há preço de posto onde a frota abasteceu — não é pesquisa de mercado.

REGRA (estudo de 01/12/2026; números e casos no README local, que não vai para o repositório). Trecho = de um abastecimento com hodômetro ao
seguinte: km = diferença das leituras; litros = tudo o que entrou depois do 1º até o que fecha, inclusive.
Mês = Σ km ÷ Σ litros dos trechos que FECHAM no mês (nunca média de médias). É o mesmo que "leitura final
− leitura inicial do mês ÷ litros sem o 1º abastecimento". Validado contra o relatório de faturamento
analítico (km e litros por carregamento), placa a placa. A conta antiga da aba Veículos saía bem abaixo do
real: o lote da bomba quase não tinha hodômetro, o km sumia e os litros ficavam.

LIMPEZA. Leitura isolada fora da sequência = digitação (pula; o trecho liga na leitura seguinte). Leitura
igual = mesma parada (os litros seguem para o próximo trecho). Salto ≥ 3.000 km ou hodômetro voltando sem
voltar depois = novo patamar (troca de painel): o trecho daquele ponto se perde.

RUÍDO. Um trecho sozinho oscila muito: o abastecimento parcial de estrada "empresta" diesel do trecho
seguinte (nem CAIS→CAIS é tanque cheio garantido). Por isso a tela julga o MÊS, com a faixa de 90% por
reamostragem dos trechos — mais larga com poucos trechos.

ALERTA = SALDO DE DIESEL. Cada trecho contra a média dos 20 trechos ANTERIORES do próprio veículo; o saldo
acumulado (real − esperado) cancela o empréstimo entre trechos. Atenção = subiu ≥ 12% e ≥ 400 L em 8
trechos, com ≥ 6 dos 9 acima do esperado; alerta = ≥ 15%. O CUSUM por trecho alarmava demais (cada
empréstimo virava alarme) e foi descartado.

GPS (painel "Onde o diesel vai" e a conferência da bomba). `embarques_posicoes_historico` e
`embarques_cargas` gravam em UTC: o relógio vai −3 h para casar com CAIS/ValeCard (BRT). Sem isso metade
dos abastecimentos do CAIS parecia "longe da bomba". A ignição do histórico nunca vem ligada: marcha lenta
não é mensurável. Carregado × vazio = mínimos quadrados dos litros sobre km carregado/vazio/sem carga,
escalado pelo normal de cada veículo.

FROTA. Veículos do `veiculos_045` com relacionamento FROTA e tipo CAVALO / CAVALO TRUCADO / TRUCK —
carreteiro paga o próprio abastecimento (decisão do Gabriel, 01/12/2026). Cada veículo é comparado com
ele mesmo, então truck e cavalo não se misturam.

Motor puro: recebe as linhas já buscadas (`montar`, `gps_painel`). `registrar(app, ...)` liga as rotas.
"""
import bisect
import math
import random
import threading
import time
import unicodedata
from datetime import date, datetime, timedelta

import cais_custo as cc
import placas as pl

LIMITE_SALTO_KM = 3000
JANELA_REF = 20             # trechos anteriores que formam o "normal" do saldo
JANELA_ALERTA = 8           # trechos olhados pelo alerta
ATENCAO_PCT, ALERTA_PCT, ALERTA_MIN_L = 0.12, 0.15, 400
MIN_TRECHOS_MOTORISTA = 8
ABAST_MINIMO_L = 20         # abaixo disso é registro de hodômetro, não abastecimento
GPS_DIAS = 90               # janela do painel "Onde o diesel vai"
UTC_PARA_BRT = timedelta(hours=-3)
TIPOS_FROTA = {'CAVALO', 'CAVALO TRUCADO', 'TRUCK'}
INICIO_DADOS = date(2026, 1, 1)   # o CAIS começa em jan/26

VC = "'public abastecimentos_valecard'"
CA = "'public vw_cais_abastecimentos'"
V45 = "'public veiculos_045'"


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
    s = str(v).replace('Z', '')[:19]
    try:
        return datetime.fromisoformat(s)
    except ValueError:
        return None


def _nome(s):
    s = unicodedata.normalize('NFKD', str(s or '')).encode('ascii', 'ignore').decode().upper()
    return ' '.join(s.split())


def _txt(v):
    s = str(v or '').strip()
    return s or None


def _mes(d):
    return f'{d:%Y-%m}'


def _arla(prod):
    return 'ARLA' in str(prod or '').upper()


def _ok(a, b):
    return 0 < b - a < LIMITE_SALTO_KM


def _kml(km, lt):
    return round(km / lt, 2) if lt > 0 else None


def _faixa(trs, semente):
    """Faixa de 90% do km/L do mês, reamostrando os trechos (300 vezes, semente fixa = número estável)."""
    if len(trs) < 3:
        return None
    rnd = random.Random(semente)
    n = len(trs); vs = []
    for _ in range(300):
        km = lt = 0.0
        for _ in range(n):
            t = trs[rnd.randrange(n)]
            km += t['km']; lt += t['litros']
        if lt > 0:
            vs.append(km / lt)
    vs.sort()
    return [round(vs[int(0.05 * (len(vs) - 1))], 2), round(vs[int(0.95 * (len(vs) - 1))], 2)]


def _mediana(xs):
    xs = sorted(xs)
    if not xs:
        return None
    m = len(xs) // 2
    return xs[m] if len(xs) % 2 else (xs[m - 1] + xs[m]) / 2


def _resolver(A, b):
    """Sistema linear pequeno (eliminação de Gauss com pivô). None se for singular."""
    n = len(b); M = [row[:] + [b[i]] for i, row in enumerate(A)]
    for c in range(n):
        p = max(range(c, n), key=lambda r: abs(M[r][c]))
        if abs(M[p][c]) < 1e-9:
            return None
        M[c], M[p] = M[p], M[c]
        for r in range(n):
            if r != c:
                f = M[r][c] / M[c][c]
                M[r] = [x - f * y for x, y in zip(M[r], M[c])]
    return [M[i][n] / M[i][i] for i in range(n)]


def meses_desde(inicio, hoje):
    out, d = [], date(inicio.year, inicio.month, 1)
    while d <= hoje:
        out.append(_mes(d))
        d = (d.replace(day=28) + timedelta(days=4)).replace(day=1)
    return out


# ───────────────────────────── consultas (DAX) ─────────────────────────────
def consultas(desde):
    d = f'DATE({desde.year},{desde.month},{desde.day})'
    return {
        'vc': (f"EVALUATE SELECTCOLUMNS(FILTER({VC}, {VC}[dch_data] >= {d}), "
               f"\"placa\",{VC}[placa],\"dt\",{VC}[dch_data],\"hod\",{VC}[nsd_hodometro],\"lt\",{VC}[ncd_quantidade],"
               f"\"prod\",{VC}[produto],\"cartao\",{VC}[numero_cartao],\"rs\",{VC}[mcd_valor_total],\"mot\",{VC}[motorista],"
               f"\"posto\",{VC}[estabelecimento],\"cidade\",{VC}[cidade],\"uf\",{VC}[uf])"),
        'cais': (f"EVALUATE SELECTCOLUMNS(FILTER({CA}, {CA}[data_ocorrencia] >= {d}), "
                 f"\"placa\",{CA}[placa],\"dt\",{CA}[data_ocorrencia],\"hod\",{CA}[hodometro],\"lt\",{CA}[litros],"
                 f"\"prod\",{CA}[produto],\"ponto\",{CA}[ponto],\"mot\",{CA}[motorista])"),
        'cad': (f"EVALUATE SELECTCOLUMNS({V45}, \"placa\",{V45}[placa],\"tipo\",{V45}[tipo],"
                f"\"rel\",{V45}[relacionamento],\"modelo\",{V45}[modelo])"),
        'notas': cc.consultas(desde)['notas'],     # notas de diesel do CAIS no 477: o preço da bomba própria
    }


# ───────────────────────────── motor ─────────────────────────────
def frota_do_cadastro(cad_rows):
    """{placa Mercosul: modelo} dos veículos motorizados da frota (CAVALO, CAVALO TRUCADO, TRUCK)."""
    out = {}
    for r in cad_rows:
        if str(r.get('rel') or '').upper() != 'FROTA' or str(r.get('tipo') or '').upper() not in TIPOS_FROTA:
            continue
        p = pl.mercosul(r.get('placa'))
        if p:
            out.setdefault(p, (_txt(r.get('modelo')) or '').title())
    return out


def _sem_repeticao(vc_rows):
    """Linhas da abastecimentos_valecard com data, sem a repetição do cartão. Devolve ([(linha, data, cartão)], duplicados)."""
    vistos, dup, out = set(), {}, []
    for r in vc_rows:
        d = _dt(r.get('dt'))
        if not d:
            continue
        cartao = _txt(r.get('cartao'))
        if cartao:
            chave = (pl.limpar(r.get('placa')), d.date(), _f(r.get('hod')), round(_f(r.get('lt')), 2), _txt(r.get('prod')), cartao)
            if chave in vistos:                          # a mesma linha do cartão duas vezes: ignora em silêncio
                m = dup.setdefault(_mes(d), {'linhas': 0, 'valor': 0.0})
                m['linhas'] += 1; m['valor'] += _f(r.get('rs'))
                continue
            vistos.add(chave)
        out.append((r, d, cartao))
    return out, {m: {'linhas': v['linhas'], 'valor': round(v['valor'], 2)} for m, v in dup.items()}


def _abastecimentos(linhas_vc, cais_rows, frota):
    """Normaliza as duas fontes: {placa: abastecimentos de diesel em ordem}."""
    por_placa = {p: [] for p in frota}
    for r, d, cartao in linhas_vc:
        p = pl.mercosul(r.get('placa'))
        if not cartao or p not in por_placa or _arla(r.get('prod')):
            continue                                     # lote manual da bomba fica fora: o CAIS é a mesma bomba
        por_placa[p].append({'dt': d + timedelta(hours=12),   # cartão só tem a data: meio-dia
                             'hod': _f(r.get('hod')), 'lt': _f(r.get('lt')), 'fonte': 'cartao', 'mot': _nome(r.get('mot')) or None})
    for r in cais_rows:
        d = _dt(r.get('dt')); p = pl.mercosul(r.get('placa'))
        if not d or p not in por_placa or _arla(r.get('prod')):
            continue
        por_placa[p].append({'dt': d, 'hod': _f(r.get('hod')), 'lt': _f(r.get('lt')), 'fonte': 'cais',
                             'mot': _nome(r.get('mot')) or None, 'ponto': _txt(r.get('ponto'))})
    for p in por_placa:
        por_placa[p].sort(key=lambda a: (a['dt'], a['hod']))
    return por_placa


CIDADE_CAIS = {'CALAN': ('UBERLANDIA', 'MG'), 'CAVAP': ('SAO JOSE DOS CAMPOS', 'SP')}


def precos(linhas_vc, cais_rows, frota, tab_nf=None):
    """Preço do diesel por mês e os abastecimentos com preço, para a visão "Preço do diesel".

    Devolve ({mês: {'geral', 'postos', 'cais', 'fonte_cais'}}, [registro]). Cada parte = {rl, litros, n}.
    `tab_nf` = tabela de preços pela nota (cais_custo.tabela_precos); vazia ou None → o CAIS fica no lote manual em
    qualquer mês (fonte_cais 'lote'). Antes de NF_DESDE o registro do CAIS leva o R$/L médio do lote no mês: é o
    único preço que esses meses têm na conta, e o lote só diz de qual bomba saiu a partir de ago/26."""
    soma, regs = {}, []
    lote_ponto = {}                                      # (mês, ponto ou None) -> [R$, litros] do lote manual

    def add(m, parte, rs, lt):
        x = soma.setdefault(m, {}).setdefault(parte, [0.0, 0.0, 0])
        x[0] += rs; x[1] += lt; x[2] += 1
    pela_nota = lambda m: bool(tab_nf) and m >= cc.NF_DESDE
    for r, d, cartao in linhas_vc:
        lt, rs, m = _f(r.get('lt')), _f(r.get('rs')), _mes(d)
        if _arla(r.get('prod')) or lt <= 0:
            continue
        if cartao:
            add(m, 'postos', rs, lt)
            if rs > 0:
                regs.append({'d': f'{d:%Y-%m-%d}', 'uf': (_txt(r.get('uf')) or '?').upper(), 'cidade': _nome(r.get('cidade')),
                             'posto': _txt(r.get('posto')) or '—', 'lt': round(lt, 2), 'rs': round(rs, 2)})
        elif not pela_nota(m):
            add(m, 'cais', rs, lt)
            for k in {None, _txt(r.get('posto'))}:
                x = lote_ponto.setdefault((m, k), [0.0, 0.0]); x[0] += rs; x[1] += lt
    for r in cais_rows:
        d = _dt(r.get('dt')); lt = _f(r.get('lt')); ponto = _txt(r.get('ponto'))
        if not d or lt <= 0 or _arla(r.get('prod')) or pl.mercosul(r.get('placa')) not in frota:
            continue
        m = _mes(d)
        if pela_nota(m):
            rl, _ = cc.preco(tab_nf, ponto, d.date(), r.get('prod'))
            if rl is None:
                continue
            add(m, 'cais', rl * lt, lt)
        else:
            x = lote_ponto.get((m, ponto)) or lote_ponto.get((m, None))
            if not x or not x[0] or not x[1]:
                continue
            rl = x[0] / x[1]
        cidade, uf = CIDADE_CAIS.get(ponto, (None, None))
        regs.append({'d': f'{d:%Y-%m-%d}', 'uf': uf, 'cidade': cidade, 'cais': ponto, 'lt': round(lt, 2), 'rs': round(rl * lt, 2)})
    mes = {}
    for m, partes in soma.items():
        g = [sum(x[i] for x in partes.values()) for i in range(3)]
        junta = lambda x: {'rl': round(x[0] / x[1], 2), 'litros': round(x[1]), 'n': x[2]} if x and x[0] > 0 and x[1] > 0 else None
        mes[m] = {'geral': junta(g), 'postos': junta(partes.get('postos')), 'cais': junta(partes.get('cais')),
                  'fonte_cais': ('nota' if pela_nota(m) else 'lote') if partes.get('cais') else None}
    regs.sort(key=lambda x: x['d'])
    return mes, regs


def _limpar_leituras(abs_):
    """Marca em cada abastecimento a leitura aproveitada ('hodl'), o segmento e o motivo do descarte."""
    idx = [i for i, a in enumerate(abs_) if a['hod'] > 0]
    for a in abs_:
        a['hodl'] = a['hod'] if a['hod'] > 0 else 0.0; a['motivo'] = ''
    seg, ult = 0, None
    for k, i in enumerate(idx):
        h = abs_[i]['hod']
        if ult is None or h == ult or _ok(ult, h):
            ult = h; abs_[i]['seg'] = seg; continue
        prox = abs_[idx[k + 1]]['hod'] if k + 1 < len(idx) else None
        if prox is not None and (_ok(ult, prox) or prox == ult):
            abs_[i]['motivo'] = f'digitação: {int(h)} fora da sequência ({int(ult)} → {int(prox)})'
            abs_[i]['hodl'] = 0.0; continue
        seg += 1; ult = h; abs_[i]['seg'] = seg
        abs_[i]['motivo'] = f'novo patamar: {int(h)} depois de {int(abs_[idx[k - 1]]["hod"])}' if k else ''
    return abs_


def _trechos(abs_):
    out, prev, acum, nab = [], None, 0.0, 0
    for a in abs_:
        if prev is None:
            if a['hodl'] > 0:
                prev, acum, nab = a, 0.0, 0
            continue
        acum += a['lt']; nab += 1
        if a['hodl'] <= 0 or a['hodl'] == prev['hodl']:
            continue
        if a.get('seg') != prev.get('seg') or not _ok(prev['hodl'], a['hodl']):
            prev, acum, nab = a, 0.0, 0
            continue
        out.append({'t0': prev['dt'], 't1': a['dt'], 'km': a['hodl'] - prev['hodl'], 'litros': acum, 'n': nab,
                    'p0': prev['fonte'], 'p1': a['fonte'], 'mot': a.get('mot')})
        prev, acum, nab = a, 0.0, 0
    return out


def _saldo_e_alertas(trs):
    """Esperado de cada trecho = km × litros/km dos 20 anteriores; saldo acumulado; janelas de alerta."""
    saldo = 0.0
    for i, t in enumerate(trs):
        ant = trs[max(0, i - JANELA_REF):i]
        km_a = sum(x['km'] for x in ant); lt_a = sum(x['litros'] for x in ant)
        t['esp'] = t['km'] * lt_a / km_a if len(ant) >= JANELA_REF // 2 and km_a > 0 else None
        saldo += (t['litros'] - t['esp']) if t['esp'] is not None else 0.0
        t['saldo'] = saldo
    alertas = []
    for i in range(JANELA_ALERTA, len(trs)):
        jan = trs[i - JANELA_ALERTA:i + 1]
        if any(x['esp'] is None for x in jan):
            continue
        sobe = jan[-1]['saldo'] - jan[0]['saldo']; lt = sum(x['litros'] for x in jan)
        pct = sobe / lt if lt else 0
        if sobe >= ALERTA_MIN_L and pct >= ATENCAO_PCT and sum(x['litros'] > x['esp'] for x in jan) >= 6:
            de, ate = jan[0]['t1'], jan[-1]['t1']
            if alertas and alertas[-1]['_ate'] >= de:
                a = alertas[-1]; a['_ate'] = ate
                a['litros'] = max(a['litros'], round(sobe)); a['pct'] = max(a['pct'], round(100 * pct))
            else:
                alertas.append({'_de': de, '_ate': ate, 'litros': round(sobe), 'pct': round(100 * pct)})
    for a in alertas:
        a['de'] = f"{a.pop('_de'):%Y-%m-%d}"; a['ate'] = f"{a.pop('_ate'):%Y-%m-%d}"
        a['nivel'] = 'alerta' if a['pct'] >= 100 * ALERTA_PCT else 'atencao'
    return alertas


def montar(vc_rows, cais_rows, cad_rows, hoje=None, agrupar_nomes=None, tab_nf=None):
    """Tudo o que a tela precisa, menos o GPS (ver `gps_painel`). Também devolve `_interno` para o GPS.

    agrupar_nomes(lista) -> {nome: representante}: o MESMO agrupamento da Jornada (jornada.agrupar_nomes
    com a similaridade do server). O cartão e a bomba escrevem o nome de jeitos diferentes (sobrenome
    abreviado × por extenso, letra trocada); sem juntar, a mesma pessoa vira duas com índices opostos."""
    hoje = hoje or date.today()
    frota = frota_do_cadastro(cad_rows)
    linhas_vc, dup = _sem_repeticao(vc_rows)
    por_placa = _abastecimentos(linhas_vc, cais_rows, frota)
    precos_mes, precos_regs = precos(linhas_vc, cais_rows, frota, tab_nf)
    preco = {m: x['geral']['rl'] for m, x in precos_mes.items() if x['geral']}
    nomes = sorted({a['mot'] for abs_ in por_placa.values() for a in abs_ if a['mot']})
    rep = agrupar_nomes(nomes) if agrupar_nomes and nomes else {}
    for abs_ in por_placa.values():
        for a in abs_:
            if a['mot']:
                a['mot'] = rep.get(a['mot'], a['mot'])
    meses = meses_desde(INICIO_DADOS, hoje)
    ult_preco = preco[min(preco)] if preco else 0.0   # mês sem diesel com valor: o preço mais próximo
    preco_mes = {}
    for m in meses:
        ult_preco = preco.get(m, ult_preco); preco_mes[m] = ult_preco

    cavalos, todos, descartes_mes, minimos = {}, [], {}, {}
    for p, abs_ in por_placa.items():
        _limpar_leituras(abs_)
        for a in abs_:
            if a['motivo'].startswith('digitação'):
                descartes_mes.setdefault(_mes(a['dt']), []).append(
                    {'placa': p, 'd': f"{a['dt']:%Y-%m-%d}", 'fonte': a['fonte'], 'hod': int(a['hod']), 'motivo': a['motivo']})
            if 0 < a['lt'] < ABAST_MINIMO_L:
                minimos.setdefault(_mes(a['dt']), []).append(
                    {'placa': p, 'd': f"{a['dt']:%Y-%m-%d}", 'litros': round(a['lt'], 2), 'fonte': a['fonte']})
        trs = _trechos(abs_)
        if not trs:
            continue
        alertas = _saldo_e_alertas(trs)
        km_t = sum(t['km'] for t in trs); lt_t = sum(t['litros'] for t in trs)
        normal = _kml(km_t, lt_t)
        por_mes = {}
        for t in trs:
            por_mes.setdefault(_mes(t['t1']), []).append(t)
        mm = {}
        for m, ts in por_mes.items():
            mots = [t['mot'] for t in ts if t['mot']]
            mot = max(set(mots), key=mots.count).title() if mots else None
            mm[m] = {'km': int(sum(t['km'] for t in ts)), 'litros': round(sum(t['litros'] for t in ts)),
                     'kml': _kml(sum(t['km'] for t in ts), sum(t['litros'] for t in ts)),
                     'faixa': _faixa(ts, f'{p}{m}'), 'trechos': len(ts),
                     'saldo': round(sum(t['litros'] - t['esp'] for t in ts if t['esp'] is not None)),
                     'motorista': mot}
        cavalos[p] = {
            'modelo': frota[p], 'normal': normal, 'meses': mm, 'alertas': alertas,
            'trechos': [{'t0': f"{t['t0']:%Y-%m-%d %H:%M}", 't1': f"{t['t1']:%Y-%m-%d %H:%M}", 'km': int(t['km']),
                         'litros': round(t['litros'], 1), 'n': t['n'], 'p0': t['p0'], 'p1': t['p1'],
                         'mot': t['mot'].title() if t['mot'] else None, 'saldo': round(t['saldo'])} for t in trs],
            'serie': [{'d': f"{t['t1']:%Y-%m-%d}", 's': round(t['saldo'])} for t in trs],
            'descartes': [{'d': f"{a['dt']:%Y-%m-%d}", 'fonte': a['fonte'], 'hod': int(a['hod']), 'motivo': a['motivo']}
                          for a in abs_ if a['motivo']],
        }
        for t in trs:
            t['p'] = p; t['base'] = lt_t / km_t if km_t else None
        todos += trs

    frota_mes = {}
    for m in meses:
        ts = [t for t in todos if _mes(t['t1']) == m]
        km = sum(t['km'] for t in ts); lt = sum(t['litros'] for t in ts)
        frota_mes[m] = {'kml': _kml(km, lt), 'km': int(km), 'litros': round(lt), 'trechos': len(ts)}
    km_ano = sum(t['km'] for t in todos); lt_ano = sum(t['litros'] for t in todos)

    mot = {}
    for t in todos:
        if t['mot'] and t['base']:
            d = mot.setdefault(t['mot'], {'trechos': 0, 'placas': set(), 'km': 0.0, 'esp': 0.0, 'lt': 0.0})
            d['trechos'] += 1; d['placas'].add(t['p']); d['km'] += t['km']; d['esp'] += t['km'] * t['base']; d['lt'] += t['litros']
    motoristas = sorted(({'nome': n.title(), 'trechos': d['trechos'], 'cavalos': len(d['placas']), 'km': int(d['km']),
                          'indice': round(d['esp'] / d['lt'], 2)} for n, d in mot.items()
                         if d['trechos'] >= MIN_TRECHOS_MOTORISTA and d['lt'] > 0), key=lambda x: -x['indice'])

    return {
        'ok': True, 'gerado_em': datetime.now().strftime('%Y-%m-%d %H:%M'), 'meses': meses, 'preco': preco_mes,
        'precos': precos_mes, 'preco_nota': bool(tab_nf), 'nf_desde': cc.NF_DESDE,
        'frota': frota_mes, 'kml_ano': _kml(km_ano, lt_ano), 'cavalos': cavalos, 'motoristas': motoristas,
        'conferencias': {'digitacao': descartes_mes, 'minimos': minimos, 'duplicado': dup},
        'regra': {'limite_salto_km': LIMITE_SALTO_KM, 'atencao_pct': int(100 * ATENCAO_PCT),
                  'alerta_pct': int(100 * ALERTA_PCT), 'alerta_min_l': ALERTA_MIN_L, 'min_trechos_motorista': MIN_TRECHOS_MOTORISTA},
        '_interno': {'trechos': todos, 'cais': [dict(a, p=p) for p, abs_ in por_placa.items() for a in abs_ if a['fonte'] == 'cais'],
                     'placas': list(frota), 'rep': rep, 'precos': precos_regs},
    }


# ───────────────────────────── GPS ─────────────────────────────
def _hav(la1, lo1, la2, lo2):
    la1, lo1, la2, lo2 = map(math.radians, (la1, lo1, la2, lo2))
    a = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
    return 2 * 6371 * math.asin(min(1.0, math.sqrt(a)))


def ler_gps(cur, placas_frota, ini, fim):
    """Posições e cargas da frota na janela [ini, fim) em BRT. O banco está em UTC."""
    grafias = sorted({g for p in placas_frota for g in pl.grafias(p)})
    u0, u1 = ini - UTC_PARA_BRT, fim - UTC_PARA_BRT
    cur.execute("""SELECT placa, data_posicao, latitude, longitude, uf FROM embarques_posicoes_historico
                    WHERE placa = ANY(%s) AND data_posicao >= %s AND data_posicao < %s
                      AND latitude IS NOT NULL AND longitude IS NOT NULL
                    ORDER BY placa, data_posicao""", (grafias, u0, u1))
    pos = {}
    for placa, t, la, lo, uf in cur.fetchall():
        pos.setdefault(pl.mercosul(placa), []).append((t + UTC_PARA_BRT, float(la), float(lo), uf))
    cur.execute("""SELECT cavalo_placa, data_saida_real, COALESCE(data_conclusao, previsao_entrega), viagem_vazia
                     FROM embarques_cargas
                    WHERE status <> 'Cancelada' AND data_saida_real IS NOT NULL
                      AND data_saida_real < %s AND COALESCE(data_conclusao, previsao_entrega, NOW()) > %s""", (u1, u0))
    cargas = {}
    for placa, a, b, vazia in cur.fetchall():
        if a and b:
            cargas.setdefault(pl.mercosul(placa), []).append((a + UTC_PARA_BRT, b + UTC_PARA_BRT, bool(vazia)))
    return pos, cargas


def gps_painel(interno, pos, cargas, ini, fim):
    """Carregado × vazio, região e corredor (trechos que fecham na janela) + abastecimento no CAIS longe da bomba."""
    trs = [t for t in interno['trechos'] if ini <= t['t1'] < fim and t['base']]
    tempos = {p: [x[0] for x in v] for p, v in pos.items()}
    feats = []
    for t in trs:
        ts, ps = tempos.get(t['p'], []), pos.get(t['p'], [])
        pts = ps[bisect.bisect_right(ts, t['t0']):bisect.bisect_right(ts, t['t1'])]
        if len(pts) < 20:
            continue
        cg = sorted(cargas.get(t['p'], []))
        km = kc = kv = 0.0; uf_km = {}
        for a, b in zip(pts, pts[1:]):
            d = _hav(a[1], a[2], b[1], b[2])
            if d > 60 or (b[0] - a[0]).total_seconds() > 4 * 3600:
                continue                                   # salto de GPS ou buraco longo de sinal
            km += d; uf_km[b[3] or '?'] = uf_km.get(b[3] or '?', 0.0) + d
            for c0, c1, vazia in cg:
                if c0 <= b[0] <= c1:
                    if vazia: kv += d
                    else: kc += d
                    break
        if km < 50 or not 0.75 <= t['km'] / km <= 1.25:
            continue                                       # GPS não conta a mesma história do hodômetro
        ufs = sorted(uf_km.items(), key=lambda x: -x[1])
        feats.append({'t': t, 'km_gps': km, 'kc': kc, 'kv': kv, 'ko': max(0.0, km - kc - kv),
                      'uf': ufs[0][0], 'rota': '/'.join(u for u, k in ufs if k > 0.15 * km),
                      'desvio': (t['litros'] / t['km']) / t['base'] - 1})
    def mq(amostra):
        X = [[f['kc'] * f['t']['base'], f['kv'] * f['t']['base'], f['ko'] * f['t']['base']] for f in amostra]
        y = [f['t']['litros'] for f in amostra]
        A = [[sum(r[i] * r[j] for r in X) for j in range(3)] for i in range(3)]
        b = [sum(r[i] * yy for r, yy in zip(X, y)) for i in range(3)]
        return _resolver(A, b)

    carga = None
    com_carga = [f for f in feats if f['kc'] + f['kv'] > 0]
    if len(com_carga) >= 15:
        s = mq(com_carga)
        rnd = random.Random('carga'); amostras = []
        for _ in range(200):
            r = mq([com_carga[rnd.randrange(len(com_carga))] for _ in com_carga])
            if r:
                amostras.append(r)
        if s and len(amostras) >= 100:
            fx = lambda i: [round(sorted(a[i] for a in amostras)[int(q * (len(amostras) - 1))], 2) for q in (0.05, 0.95)]
            fc, fv = fx(0), fx(1)
            carga = {'carregado': round(s[0], 2), 'vazio': round(s[1], 2), 'sem_carga': round(s[2], 2),
                     'faixa_carregado': fc, 'faixa_vazio': fv, 'trechos': len(com_carga),
                     'km_carregado': int(sum(f['kc'] for f in com_carga)), 'km_vazio': int(sum(f['kv'] for f in com_carga)),
                     'suficiente': (fv[1] - fv[0]) <= 0.25 and (fc[1] - fc[0]) <= 0.25}

    def grupo(chave, minimo=5):
        g = {}
        for f in feats:
            g.setdefault(f[chave], []).append(f)
        return sorted(({'nome': k, 'trechos': len(v), 'km': int(sum(f['t']['km'] for f in v)),
                        'desvio': round(100 * _mediana([f['desvio'] for f in v]))} for k, v in g.items() if len(v) >= minimo),
                      key=lambda x: x['desvio'])

    # bomba: posição do caminhão na hora do abastecimento do CAIS (±30 min)
    perto = []
    for a in interno['cais']:
        if not (ini <= a['dt'] < fim) or not a.get('ponto'):
            continue
        ts, ps = tempos.get(a['p'], []), pos.get(a['p'], [])
        cand = ps[bisect.bisect_left(ts, a['dt'] - timedelta(minutes=30)):bisect.bisect_right(ts, a['dt'] + timedelta(minutes=30))]
        if cand:
            x = min(cand, key=lambda x: abs((x[0] - a['dt']).total_seconds()))
            perto.append((a, x[1], x[2]))
    bomba, local = [], {}
    for ponto in {a['ponto'] for a, _, _ in perto}:
        ls = [(la, lo) for a, la, lo in perto if a['ponto'] == ponto]
        if len(ls) >= 5:
            local[ponto] = (_mediana([l[0] for l in ls]), _mediana([l[1] for l in ls]))
    for a, la, lo in perto:
        if a['ponto'] in local:
            d = _hav(la, lo, *local[a['ponto']])
            if d > 10:
                bomba.append({'placa': a['p'], 'quando': f"{a['dt']:%Y-%m-%d %H:%M}", 'ponto': a['ponto'],
                              'litros': round(a['lt'], 1), 'km': round(d)})
    return {'ok': True, 'de': f'{ini:%Y-%m-%d}', 'ate': f'{fim - timedelta(days=1):%Y-%m-%d}',
            'trechos_gps': len(feats), 'carga': carga, 'regiao': grupo('uf'), 'corredor': grupo('rota'),
            'bomba': sorted(bomba, key=lambda b: b['quando'], reverse=True),
            'bomba_conferidos': len(perto), 'bombas': {k: [round(v[0], 4), round(v[1], 4)] for k, v in local.items()}}


# ───────────────────────────── rotas ─────────────────────────────
_CACHE, _TRAVA, _TTL = {}, threading.Lock(), 600


def _cache(chave, gerar):
    with _TRAVA:
        e = _CACHE.get(chave)
        if e and time.time() - e[0] < _TTL:
            return e[1]
    v = gerar()
    with _TRAVA:
        _CACHE[chave] = (time.time(), v)
    return v


_FONTE = {}


def dados():
    """O resultado da aba (cache de `_TTL`). Precisa do `registrar` antes: é ele que diz de onde ler."""
    dax_rows, agrupar_nomes = _FONTE['dax_rows'], _FONTE.get('agrupar_nomes')

    def gerar():
        q = consultas(INICIO_DADOS)
        try:
            tab_nf, _, _ = cc.tabela_precos(cc.ler_notas(dax_rows(q['notas'])), None)
        except Exception as e:                           # sem as notas o km/L continua; só o preço do CAIS cai no lote
            tab_nf = None
            print(f'⚠️  Consumo: notas do CAIS indisponíveis ({e})')
        return montar(dax_rows(q['vc']), dax_rows(q['cais']), dax_rows(q['cad']), agrupar_nomes=agrupar_nomes, tab_nf=tab_nf)
    return _cache('dados', gerar)


def km_litros(placas, meses):
    """{placa Mercosul: (km, litros)} dos trechos que FECHAM nos `meses` ('AAAA-MM') — a conta da aba, para a aba
    Veículos (23/12/2026). Placa fora da frota (carreteiro, agregado) não entra: não tem km/L medido aqui."""
    alvo, ms, out = {pl.mercosul(p) for p in placas}, set(meses), {}
    for t in dados()['_interno']['trechos']:
        if t['p'] in alvo and _mes(t['t1']) in ms:
            km, lt = out.get(t['p'], (0.0, 0.0))
            out[t['p']] = (km + t['km'], lt + t['litros'])
    return out


def km_litros_motorista(nome, meses):
    """(km, litros) dos trechos fechados nos `meses` pelo motorista — com o mesmo agrupamento de grafias da aba
    (o nome do cartão e o da bomba vêm escritos de jeitos diferentes). (0, 0) se não achar."""
    d = dados()['_interno']
    n = _nome(nome)
    alvo = d['rep'].get(n, n)
    km = lt = 0.0
    for t in d['trechos']:
        if t['mot'] == alvo and _mes(t['t1']) in set(meses):
            km += t['km']; lt += t['litros']
    return km, lt


def coordenadas(cur, cidades):
    """{'CIDADE|UF': [lat, lng]} do centro do município (municipios_ibge)."""
    cur.execute("""SELECT m.cidade_normalizada, m.uf, m.latitude, m.longitude FROM municipios_ibge m
                     JOIN unnest(%s::text[], %s::text[]) AS c(cidade, uf)
                       ON m.cidade_normalizada = c.cidade AND m.uf = c.uf""",
                ([c for c, _ in cidades], [u for _, u in cidades]))
    return {f'{c}|{u.strip()}': [float(la), float(lo)] for c, u, la, lo in cur.fetchall()}


def registrar(app, page_required, dax_rows, get_db, agrupar_nomes=None):
    """Liga /consumo, /api/consumo, /api/consumo/precos e /api/consumo/gps. `dax_rows(q)` devolve as linhas limpas do dataset principal;
    `agrupar_nomes` junta as grafias do motorista (o da Jornada)."""
    from flask import jsonify, request, send_from_directory
    _FONTE.update(dax_rows=dax_rows, agrupar_nomes=agrupar_nomes)

    @app.route('/consumo')
    @page_required('consumo')
    def consumo_page():
        return send_from_directory('.', 'consumo.html')

    @app.route('/api/consumo')
    @page_required('consumo')
    def api_consumo():
        try:
            d = dados()
            return jsonify({k: v for k, v in d.items() if k != '_interno'})
        except Exception as e:
            return jsonify({'ok': False, 'error': str(e)}), 500

    @app.route('/api/consumo/precos')
    @page_required('consumo')
    def api_consumo_precos():
        def gerar():
            regs = dados()['_interno']['precos']
            cidades = sorted({(r['cidade'], r['uf']) for r in regs if r['cidade'] and r['uf']})
            conn = get_db()
            try:
                with conn.cursor() as cur:
                    coords = coordenadas(cur, cidades)
            finally:
                conn.close()
            return {'ok': True, 'registros': regs, 'coords': coords}
        try:
            return jsonify(_cache('precos', gerar))
        except Exception as e:
            return jsonify({'ok': False, 'error': str(e)}), 500

    @app.route('/api/consumo/gps')
    @page_required('consumo')
    def api_consumo_gps():
        mes = request.args.get('mes') or _mes(date.today())
        try:
            fim_mes = datetime.strptime(mes + '-01', '%Y-%m-%d')
        except ValueError:
            return jsonify({'ok': False, 'error': 'mes inválido (AAAA-MM)'}), 400
        fim = (fim_mes.replace(day=28) + timedelta(days=4)).replace(day=1)
        ini = fim - timedelta(days=GPS_DIAS)

        def gerar():
            d = dados()
            conn = get_db()
            try:
                with conn.cursor() as cur:
                    pos, cargas = ler_gps(cur, d['_interno']['placas'], ini, fim)
            finally:
                conn.close()
            return gps_painel(d['_interno'], pos, cargas, ini, fim)
        try:
            return jsonify(_cache('gps' + mes, gerar))
        except Exception as e:
            return jsonify({'ok': False, 'error': str(e)}), 500
