# -*- coding: utf-8 -*-
"""Manutenção (aba `manutencao`, 03/12/2026) — o que o Fleetcon tem por veículo e a conciliação com o 477.

FONTES. Fleetcon = dataset `fleetcon` do Power BI (ODBC `dsn=Fleetcom` → Firebird do Fleetcon na nuvem, pelo
gateway do SLTBL-10; atualiza 06/12/16h). 477 = dataset do DRE, eventos de manutenção da aba Veículos: 5150
cavalo peça, 5154 cavalo serviço, 5153 carreta serviço, 5155 carreta peça. Nada é copiado: tudo é lido por
executeQueries com 10 min de cache. CADFRN/CADMEC têm CPF, RG e salário: daqui só sai CNPJ e nome fantasia.

MODELO DO FLEETCON (medido em 03/12/2026). O fato é o ARQIME (item de manutenção executado): veículo pela
parada (ARQIME.PK_ARQPAM → ARQPAM.PK_CADVEI → CADVEI.PLACA), data DATA_EXEC, custo = peças externas
(TOTAL_ARQPE) + peças internas/estoque (TOTAL_ARQPI) + mão de obra externa (TOTAL_ARQMOE) + interna
(TOTAL_ARQMOI). As peças estão no ARQPCA (PK_ARQIME), com fornecedor, NF e descrição. A OS (ARQOSE) tem os
valores zerados — só o número. PREV_CORR (88 com 1, 2 com 0) ainda sem significado confirmado: a tela mostra o
código. FALTA_NF_PEC/FALTA_NF_M_O = o próprio Fleetcon marcando que a NF não foi informada.

CONCILIAÇÃO. A unidade é a NOTA do 477 (é ela que tem o dinheiro); a data é a da NF (emissão). Começa no 1º
lançamento do Fleetcon (decisão do Gabriel, 03/12/2026: "a partir de quando começaram os lançamentos"). Do
lado do Fleetcon, "documento" = as peças de um fornecedor numa NF (ou numa data, quando a NF não foi
digitada) e cada mão de obra externa (que no Fleetcon não tem fornecedor nem NF). Passes, nesta ordem:
  1. CNPJ + nº da NF (várias peças/OS podem cair na mesma nota);
  2. CNPJ + mesmo valor (±1%) até 30 dias, os pares mais próximos primeiro, cada nota uma vez;
  3. CNPJ + até 15 dias + cabe no que sobra da nota (o Fleetcon lançou só parte dela);
  4. mão de obra externa: mesmo valor (±1%) até 15 dias, só eventos de serviço.
Os passes 3 e 4 são SUGESTÃO (precisam de alguém confirmar); 1, 2 e o vínculo manual são conciliado. O que
alguém faz na tela (vincular, recusar sugestão, "não se aplica", "interno") fica no Postgres e vence o
automático, que é refeito a cada leitura. Fornecedor com RIZZA no nome = peça do estoque próprio: interno.

Motor puro (`montar`); `registrar(app, ...)` liga as rotas.
"""
import os
import re
import threading
import time
from collections import defaultdict
from datetime import date, datetime

import placas as pl

DATASET = os.getenv('POWERBI_FLEETCON_DATASET_ID', '8e193bb1-5ec0-43eb-8921-40757c370b2e')
# descr_evento no 477: 5150 PECAS MANUTENCAO CAVALO, 5154 SERVICO MANUTENCAO CAVALOS, 5153 SERVICOS MANUTENCAO
# CARRETA, 5155 PECAS MANUTENCAO CARRETA (conferido 03/12/2026 — a 1ª versão tinha 5150/5154 trocados)
EVENTOS = {'5150': ('CAVALO', 'peça'), '5154': ('CAVALO', 'serviço'),
           '5153': ('CARRETA', 'serviço'), '5155': ('CARRETA', 'peça')}
TPV = {100025: 'CARRETA', 20000320: 'CAVALO', 100022: 'CAVALO'}   # CADVEI.PK_CADTPV (CADTPV não subiu)
INICIO_PADRAO = date(2026, 6, 19)       # 1º lançamento do Fleetcon; vale o que o Fleetcon disser
JANELA_VALOR, JANELA_PARTE, JANELA_MO, JANELA_CAND = 30, 15, 15, 45
TOL_VALOR = 0.01                        # "mesmo valor" = ±1% (mín. R$ 1)
TOL_FECHA = 0.02                        # a nota "fecha" com o Fleetcon se a diferença ≤ 2% (mín. R$ 1)
FORTES = {'CNPJ + NF', 'CNPJ + mesmo valor', 'manual'}
MAX_CAND = 8

T477 = "'public consulta_despesas_477'"
V45 = "'public veiculos_045'"


# ───────────────────────────── utilidades ─────────────────────────────
def _f(v):
    try:
        return float(v) if v not in (None, '') else 0.0
    except (TypeError, ValueError):
        return 0.0


def _d(v):
    if not v:
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    try:
        return date.fromisoformat(str(v)[:10])
    except ValueError:
        return None


def _dig(s):
    return re.sub(r'\D', '', str(s or ''))


def _nf(s):
    return _dig(s).lstrip('0')


def _iso(d):
    return f'{d:%Y-%m-%d}' if d else None


def _mes(d):
    return f'{d:%Y-%m}' if d else None


def _dias(a, b):
    return abs((a - b).days) if a and b else 999


RE_PLACA = re.compile(r'\b([A-Z]{3})\s?-?\s?(\d[A-Z0-9]\d{2})\b')


# ───────────────────────────── consultas ─────────────────────────────
def consultas_fleetcon():
    pai = 'LOOKUPVALUE(ARQOSEI[PK_ARQOSE], ARQOSEI[PK_ARQOSEI], ARQIME[PK_ARQOSEI])'
    return {
        'ime': ('EVALUATE SELECTCOLUMNS(ARQIME, "ime", ARQIME[PK_ARQIME], "pam", ARQIME[PK_ARQPAM], '
                '"data", ARQIME[DATA_EXEC_ARQIME], "pe", ARQIME[TOTAL_ARQPE_ARQIME], "pi", ARQIME[TOTAL_ARQPI_ARQIME], '
                '"pa", ARQIME[TOTAL_ARQPA_ARQIME], "moe", ARQIME[TOTAL_ARQMOE_ARQIME], "moi", ARQIME[TOTAL_ARQMOI_ARQIME], '
                '"custo", ARQIME[CUSTO_TOTAL_ARQIME], "pc", ARQIME[PREV_CORR_ARQIME], '
                '"fnp", ARQIME[FALTA_NF_PEC_ARQIME], "fnm", ARQIME[FALTA_NF_M_O_ARQIME], '
                f'"os", LOOKUPVALUE(ARQOSE[N_OS_ARQOSE], ARQOSE[PK_ARQOSE], {pai}), '
                f'"oskm", LOOKUPVALUE(ARQOSE[KM_HOD_ARQOSE], ARQOSE[PK_ARQOSE], {pai}))'),
        'pam': ('EVALUATE SELECTCOLUMNS(ARQPAM, "pam", ARQPAM[PK_ARQPAM], "vei", ARQPAM[PK_CADVEI], '
                '"ini", ARQPAM[DATA_INICIO_ARQPAM], "fim", ARQPAM[DATA_FIM_ARQPAM], "km", ARQPAM[KM_HOD_ARQPAM], '
                '"valor", ARQPAM[VALOR_MANUT_ARQPAM])'),
        'pca': ('EVALUATE SELECTCOLUMNS(ARQPCA, "pca", ARQPCA[PK_ARQPCA], "ime", ARQPCA[PK_ARQIME], '
                '"desc", ARQPCA[DESCRICAO_ARQPCA], "qt", ARQPCA[QT_ARQPCA], "v", ARQPCA[VALOR_TOTAL_ARQPCA], '
                '"nf", ARQPCA[N_NF_ARQPCA], "em", ARQPCA[DATA_EMISSAO_ARQPCA], "ent", ARQPCA[DATA_ENTRADA_ARQPCA], '
                '"frn", ARQPCA[PK_CADFRN])'),
        'vei': ('EVALUATE SELECTCOLUMNS(CADVEI, "vei", CADVEI[PK_CADVEI], "placa", CADVEI[PLACA_CADVEI], '
                '"ativo", CADVEI[ATIVO_CADVEI], "tpv", CADVEI[PK_CADTPV])'),
        # só CNPJ e nome fantasia — a CADFRN tem dado pessoal de autônomo
        'frn': ('EVALUATE SELECTCOLUMNS(CADFRN, "frn", CADFRN[PK_CADFRN], "cnpj", CADFRN[CNPJ_CADFRN], '
                '"nome", CADFRN[NOME_FANTASIA_CADFRN])'),
    }


def consulta_477(desde):
    d = f'DATE({desde.year},{desde.month},{desde.day})'
    evs = ','.join(f'"{e}"' for e in EVENTOS)
    return (f"EVALUATE SELECTCOLUMNS(FILTER({T477}, {T477}[evento] IN {{{evs}}} && {T477}[emissao] >= {d}), "
            f"\"uni\",{T477}[uni],\"lanc\",{T477}[numlancto],\"ev\",{T477}[evento],\"cnpj\",{T477}[cnpj_fornecedor],"
            f"\"forn\",{T477}[nome_fornecedor],\"nf\",{T477}[nfiscal],\"em\",{T477}[emissao],\"comp\",{T477}[mes_competencia],"
            f"\"v\",{T477}[vlr_final],\"hist\",{T477}[historico_despesa],\"nfe\",{T477}[chave_nfiscal])")


def consulta_477_chaves(desde):
    """Chaves de NF-e lançadas no 477 em QUALQUER evento — para saber qual XML do 695 não tem lançamento."""
    d = f'DATE({desde.year},{desde.month},{desde.day})'
    return (f"EVALUATE DISTINCT(SELECTCOLUMNS(FILTER({T477}, {T477}[emissao] >= {d} && LEN({T477}[chave_nfiscal]) = 44), "
            f"\"chave\", {T477}[chave_nfiscal], \"ev\", {T477}[evento]))")


def consulta_045():
    return f"EVALUATE SELECTCOLUMNS({V45}, \"placa\",{V45}[placa],\"rel\",{V45}[relacionamento],\"tipo\",{V45}[tipo])"


def inicio_fleetcon(r):
    ds = [_d(x.get('data')) for x in r['ime']] + [_d(x.get('em')) or _d(x.get('ent')) for x in r['pca']]
    ds = [d for d in ds if d]
    return min(ds) if ds else INICIO_PADRAO


# ───────────────────────────── Fleetcon ─────────────────────────────
def ler_fleetcon(r, v45_rows):
    """(veículos, serviços, documentos). Serviço = um ARQIME; documento = peças de um fornecedor numa NF (ou
    numa data) ou uma mão de obra externa."""
    frn = {x['frn']: x for x in r['frn']}
    pam = {x['pam']: x for x in r['pam']}
    t45 = {}
    for x in v45_rows:
        p, t = pl.mercosul(x.get('placa')), str(x.get('tipo') or '').upper()
        if p and t and (p not in t45 or str(x.get('rel') or '').upper() == 'FROTA'):
            t45[p] = t

    def tipo(placa, tpv):
        t = t45.get(placa) or TPV.get(tpv) or ''
        return 'CARRETA' if 'CARRETA' in t else ('CAVALO' if t else '')

    veiculos = {}
    for x in r['vei']:
        p = pl.mercosul(x.get('placa'))
        if p:
            veiculos[x['vei']] = {'placa': p, 'tipo': tipo(p, x.get('tpv')), 'ativo': bool(x.get('ativo'))}

    servicos = {}
    for x in r['ime']:
        pa = pam.get(x.get('pam')) or {}
        v = veiculos.get(pa.get('vei')) or {}
        d = _d(x.get('data')) or _d(pa.get('ini'))
        km = _f(pa.get('km')) or _f(x.get('oskm')) or None
        servicos[x['ime']] = {
            'ime': x['ime'], 'parada': x.get('pam'), 'placa': v.get('placa'), 'tipo': v.get('tipo'),
            'data': _iso(d), 'mes': _mes(d), 'os': x.get('os'), 'km': round(km) if km else None,
            'pecas_ext': round(_f(x.get('pe')) + _f(x.get('pa')), 2), 'pecas_int': round(_f(x.get('pi')), 2),
            'mo_ext': round(_f(x.get('moe')), 2), 'mo_int': round(_f(x.get('moi')), 2),
            'total': round(_f(x.get('custo')), 2), 'prev_corr': x.get('pc'),
            'falta_nf_peca': bool(x.get('fnp')), 'falta_nf_mo': bool(x.get('fnm')),
            'itens': [], 'docs': [], '_d': d}

    docs = {}
    for x in r['pca']:
        f = frn.get(x.get('frn')) or {}
        cnpj, nome = _dig(f.get('cnpj')), (f.get('nome') or '').strip() or None
        nf, d = _nf(x.get('nf')), _d(x.get('em')) or _d(x.get('ent'))
        quem = cnpj or f"frn{x.get('frn') or ''}"
        did = f"P|{quem}|{nf}" if nf else f"P|{quem}|D{_iso(d)}"
        s = servicos.get(x.get('ime'))
        doc = docs.setdefault(did, {'id': did, 'tipo': 'peça', 'cnpj': cnpj, 'forn': nome, 'nf': nf, '_d': d,
                                    'v': 0.0, 'itens': [], 'servicos': [], 'placas': set(),
                                    'interno': 'RIZZA' in (nome or '').upper()})
        doc['v'] += _f(x.get('v'))
        doc['itens'].append({'desc': x.get('desc'), 'qt': _f(x.get('qt')), 'v': round(_f(x.get('v')), 2)})
        if s:
            doc['servicos'].append(s['ime'])
            if s['placa']:
                doc['placas'].add(s['placa'])
            s['itens'].append({'desc': x.get('desc'), 'qt': _f(x.get('qt')), 'v': round(_f(x.get('v')), 2),
                               'forn': nome, 'nf': nf or None, 'doc': did})
            if did not in s['docs']:
                s['docs'].append(did)
    for s in servicos.values():
        if s['mo_ext'] > 0:
            did = f"M|{s['ime']}"
            docs[did] = {'id': did, 'tipo': 'mão de obra externa', 'cnpj': '', 'forn': None, 'nf': '',
                         '_d': s['_d'], 'v': s['mo_ext'], 'itens': [], 'servicos': [s['ime']],
                         'placas': {s['placa']} if s['placa'] else set(), 'interno': False}
            s['docs'].append(did)
    return veiculos, servicos, docs


# ───────────────────────────── 477 ─────────────────────────────
def ler_477(rows):
    """Uma nota por lançamento (uni + numlancto; as parcelas somam)."""
    out = {}
    for x in rows:
        ev = str(x.get('ev') or '')
        if ev not in EVENTOS:
            continue
        chave = f"{x.get('uni') or ''}|{x.get('lanc')}"
        d = _d(x.get('em'))
        hist = ' '.join(str(x.get('hist') or '').split())
        n = out.setdefault(chave, {
            'chave': chave, 'lanc': f"{x.get('uni') or ''} {x.get('lanc')}".strip(), 'ev': ev,
            'classe': EVENTOS[ev][0], 'natureza': EVENTOS[ev][1], 'cnpj': _dig(x.get('cnpj')),
            'forn': x.get('forn'), 'nf': _nf(x.get('nf')), '_d': d, 'comp': x.get('comp'), 'v': 0.0, 'hist': hist,
            'nfe': _dig(x.get('nfe')) if len(_dig(x.get('nfe'))) == 44 else None,
            'placa_hist': sorted({pl.mercosul(a + b) for a, b in RE_PLACA.findall(hist.upper())})})
        n['v'] += _f(x.get('v'))
    return out


# ───────────────────────────── NF-e (XML do SSW 695) ─────────────────────────────
RE_KM = re.compile(r'\bKM\b\s*[:.\-]?\s*(\d{1,3}(?:\.\d{3})+|\d{3,7})\b')
RE_OS = re.compile(r'\bO\.?S\.?\b\s*(?:N[º°O.]*)?\s*[:.\-]?\s*(\d{3,8})\b')


def ler_infcpl(txt):
    """Placa, km e OS que a oficina escreveu nas informações complementares da NF (vêm em ~1/3 das notas)."""
    t = ' '.join(str(txt or '').upper().split())
    placas = sorted({p for p in (pl.mercosul(a + b) for a, b in RE_PLACA.findall(t)) if p})
    km = [int(k.replace('.', '')) for k in RE_KM.findall(t)]
    km = [k for k in km if 1000 <= k <= 5_000_000]
    os_ = RE_OS.findall(t)
    return placas, (km[0] if km else None), (os_[0] if os_ else None)


def ler_nfe(cab, itens):
    """{chave: NF-e} das tabelas nfe_despesas_695 (+ _itens). Valor do item = vProd − desconto + frete/seguro/
    outras/IPI do item (é o que a soma da nota dá; em ~1/5 das notas a soma dos vProd ≠ total da NF)."""
    out = {}
    for x in cab:
        placas, km, os_ = ler_infcpl(x.get('inf_cpl'))
        d = _d(x.get('emissao_data'))
        out[x['chave']] = {
            'chave': x['chave'], 'numero': str(x.get('numero') or ''), 'serie': x.get('serie'), '_d': d,
            'cnpj': _dig(x.get('emit_doc')), 'forn': x.get('emit_fantasia') or x.get('emit_nome'),
            'razao': x.get('emit_nome'), 'uf': x.get('emit_uf'), 'nat_op': x.get('nat_op'),
            'v_prod': _f(x.get('v_prod')), 'v_desc': _f(x.get('v_desc')), 'v_frete': _f(x.get('v_frete')),
            'v_outro': _f(x.get('v_outro')) + _f(x.get('v_seg')), 'v_ipi': _f(x.get('v_ipi')), 'v_st': _f(x.get('v_st')),
            'v_nf': _f(x.get('v_nf')), 'inf_cpl': ' '.join(str(x.get('inf_cpl') or '').split()) or None,
            'placas': placas, 'km': km, 'os': os_, 'itens': []}
    for i in sorted(itens, key=lambda i: (i['chave'], i['n_item'])):
        n = out.get(i['chave'])
        if not n:
            continue
        v = _f(i.get('vprod')) - _f(i.get('vdesc')) + _f(i.get('vfrete')) + _f(i.get('vseg')) + _f(i.get('voutro')) + _f(i.get('vipi'))
        n['itens'].append({'n': i['n_item'], 'cod': i.get('cprod'), 'desc': i.get('xprod'), 'ncm': i.get('ncm'),
                           'un': i.get('ucom'), 'qt': _f(i.get('qcom')), 'vu': round(_f(i.get('vuncom')), 4),
                           'vprod': round(_f(i.get('vprod')), 2), 'vdesc': round(_f(i.get('vdesc')), 2) or None,
                           'v': round(v, 2), 'ped': i.get('xped'), 'obs': i.get('infadprod')})
    return out


def ligar_nfe(nfes, notas, docs, chaves_477):
    """NF-e ↔ nota do 477 pela chave (ou CNPJ + nº quando o 477 não tem a chave); NF-e ↔ documento do Fleetcon
    por CNPJ + nº. Devolve as NF-e sem lançamento em evento nenhum do 477."""
    por_num = defaultdict(list)
    for k, x in nfes.items():
        por_num[(x['cnpj'][:8], x['numero'].lstrip('0'))].append(k)
    for x in nfes.values():
        x['notas'], x['docs'] = [], []
    for n in notas.values():
        k = n['nfe'] if n['nfe'] in nfes else None
        if not k and n['nf']:
            c = por_num.get((n['cnpj'][:8], n['nf']), [])
            k = c[0] if len(c) == 1 else None
            n['nfe_como'] = 'CNPJ + nº' if k else None
        else:
            n['nfe_como'] = 'chave' if k else None
        n['nfe'] = k
        if k:
            nfes[k]['notas'].append(n['chave'])
    for f in docs.values():
        c = por_num.get((f['cnpj'][:8], f['nf']), []) if f['cnpj'][:8] and f['nf'] else []
        f['nfe'] = c[0] if len(c) == 1 else None
        if f['nfe']:
            nfes[f['nfe']]['docs'].append(f['id'])
    return [k for k, x in nfes.items() if k not in chaves_477 and not x['notas']]


# ───────────────────────────── conciliação ─────────────────────────────
def conciliar(notas, docs, vinculos=(), marcas=None):
    """Liga notas do 477 a documentos do Fleetcon. `vinculos` = [(chave_477, doc, 'vincular'|'recusar')];
    `marcas` = {chave: 'nao_aplica'|'interno'}. Mexe nos dicionários: nota['filhos'], doc['par'/'como']."""
    marcas = marcas or {}
    recusado = {(c, d) for c, d, a in vinculos if a == 'recusar'}
    for n in notas.values():
        n['filhos'], n['resto'], n['marca'] = [], n['v'], marcas.get(n['chave'])
    for f in docs.values():
        f['par'], f['como'] = None, None
        m = marcas.get(f['id'])                          # 'nao_interno' desliga o interno automático
        f['marca'] = None if m == 'nao_interno' else (m or ('interno' if f['interno'] else None))

    livre_n = lambda n: n['marca'] != 'nao_aplica'
    livre_f = lambda f: f['par'] is None and f['marca'] != 'interno'

    def casar(f, n, como):
        f['par'], f['como'] = n['chave'], como
        n['filhos'].append(f['id'])
        n['resto'] -= f['v']

    for c, did, a in vinculos:                                            # manual primeiro
        n, f = notas.get(c), docs.get(did)
        if a == 'vincular' and n and f and f['par'] is None and livre_n(n):
            casar(f, n, 'manual')

    L = [n for n in notas.values() if livre_n(n)]
    por_cnpj = defaultdict(list)
    for n in L:
        if n['cnpj'][:8]:
            por_cnpj[n['cnpj'][:8]].append(n)
    ok = lambda n, f: (n['chave'], f['id']) not in recusado
    mesmo_valor = lambda n, f: abs(n['v'] - f['v']) <= max(1.0, TOL_VALOR * n['v'])
    pecas = [f for f in docs.values() if f['tipo'] == 'peça' and f['cnpj'][:8]]

    for f in pecas:                                                       # 1 CNPJ + NF
        if livre_f(f) and f['nf']:
            c = [n for n in por_cnpj.get(f['cnpj'][:8], []) if n['nf'] == f['nf'] and ok(n, f)]
            if c:
                casar(f, min(c, key=lambda n: abs(n['resto'] - f['v'])), 'CNPJ + NF')
    cand = sorted(((_dias(n['_d'], f['_d']), f['id'], f, n) for f in pecas if livre_f(f)   # 2 CNPJ + valor
                   for n in por_cnpj.get(f['cnpj'][:8], [])
                   if not n['filhos'] and _dias(n['_d'], f['_d']) <= JANELA_VALOR and mesmo_valor(n, f) and ok(n, f)),
                  key=lambda x: (x[0], x[1]))
    for _d_, _i, f, n in cand:
        if livre_f(f) and not n['filhos']:
            casar(f, n, 'CNPJ + mesmo valor')
    for f in sorted((f for f in pecas if livre_f(f)), key=lambda f: -f['v']):   # 3 parte da nota
        c = [n for n in por_cnpj.get(f['cnpj'][:8], [])
             if _dias(n['_d'], f['_d']) <= JANELA_PARTE and n['resto'] >= f['v'] - 1 and ok(n, f)]
        if c:
            casar(f, min(c, key=lambda n: (_dias(n['_d'], f['_d']), n['resto'])), 'CNPJ + data (parte da nota)')
    for f in sorted((f for f in docs.values() if f['tipo'] != 'peça' and livre_f(f)), key=lambda f: -f['v']):  # 4 MO
        c = [n for n in L if not n['filhos'] and n['natureza'] == 'serviço' and _dias(n['_d'], f['_d']) <= JANELA_MO
             and mesmo_valor(n, f) and ok(n, f)]
        if c:
            casar(f, min(c, key=lambda n: _dias(n['_d'], f['_d'])), 'valor + data (mão de obra)')

    for n in notas.values():
        fs = [docs[i] for i in n['filhos']]
        if n['marca'] == 'nao_aplica':
            n['situacao'] = 'nao_aplica'
        elif not fs:
            n['situacao'] = 'falta'
        elif any(f['como'] not in FORTES for f in fs):
            n['situacao'] = 'sugestao'
        elif abs(n['resto']) > max(1.0, TOL_FECHA * n['v']):
            n['situacao'] = 'parcial'
        else:
            n['situacao'] = 'conciliado'
    for f in docs.values():
        f['situacao'] = 'casado' if f['par'] else ('interno' if f['marca'] == 'interno' else 'sem_par')


def candidatos(notas, docs):
    """Para a gaveta: até MAX_CAND documentos do Fleetcon que podem ser de cada nota (e o contrário). Mesmo CNPJ
    até 45 dias; mão de obra (sem CNPJ) para nota de serviço com valor parecido (±15%) até 45 dias."""
    cn, cf = defaultdict(list), defaultdict(list)
    for n in notas.values():
        if n['situacao'] in ('conciliado', 'nao_aplica'):
            continue
        for f in docs.values():
            if f['par'] == n['chave'] or f['situacao'] == 'interno':
                continue
            dd = _dias(n['_d'], f['_d'])
            if dd > JANELA_CAND:
                continue
            if f['cnpj'][:8] and f['cnpj'][:8] == n['cnpj'][:8]:
                nota = 0
            elif not f['cnpj'] and n['natureza'] == 'serviço' and abs(n['v'] - f['v']) <= 0.15 * max(n['v'], f['v']):
                nota = 1
            else:
                continue
            k = (nota, f['par'] is not None, dd, abs(n['v'] - f['v']))
            cn[n['chave']].append((k, f['id']))
            if f['situacao'] == 'sem_par':
                cf[f['id']].append(((nota, dd, abs(n['v'] - f['v'])), n['chave']))
    return ({k: [i for _, i in sorted(v)[:MAX_CAND]] for k, v in cn.items()},
            {k: [i for _, i in sorted(v)[:MAX_CAND]] for k, v in cf.items()})


# ───────────────────────────── montagem ─────────────────────────────
def montar(r, vinculos=(), marcas=None, hoje=None):
    """`r` = {'fleetcon': {ime, pam, pca, vei, frn}, '477': [...], '045': [...]} e, se o robô do 695 já gravou,
    'nfe_cab'/'nfe_itens' (Postgres) e '477_chaves' (chaves de NF-e do 477 em qualquer evento)."""
    hoje = hoje or date.today()
    veiculos, servicos, docs = ler_fleetcon(r['fleetcon'], r['045'])
    notas = ler_477(r['477'])
    inicio = inicio_fleetcon(r['fleetcon'])
    notas = {k: n for k, n in notas.items() if n['_d'] and inicio <= n['_d'] <= hoje}
    conciliar(notas, docs, vinculos, marcas)
    cand_n, cand_f = candidatos(notas, docs)
    marcas = marcas or {}
    nfes = {k: x for k, x in ler_nfe(r.get('nfe_cab') or [], r.get('nfe_itens') or []).items()
            if x['_d'] and inicio <= x['_d'] <= hoje}
    sem_477 = ligar_nfe(nfes, notas, docs, {_dig(x.get('chave')) for x in r.get('477_chaves') or []})
    # para a NF-e sem lançamento: notas de manutenção do 477 do mesmo fornecedor até 30 dias, mesmo valor primeiro
    # (a chave ou o nº podem ter sido digitados errados no SSW) — só mostra, não liga sozinho
    por_cnpj = defaultdict(list)
    for n in notas.values():
        por_cnpj[n['cnpj'][:8]].append(n)
    for k in sem_477:
        x = nfes[k]
        mv = lambda n: abs(n['v'] - x['v_nf']) <= max(1.0, TOL_VALOR * x['v_nf'])
        c = [n for n in por_cnpj.get(x['cnpj'][:8], []) if _dias(n['_d'], x['_d']) <= JANELA_VALOR]
        x['parecidas'] = [n['chave'] for n in sorted(c, key=lambda n: (not mv(n), _dias(n['_d'], x['_d'])))][:MAX_CAND]
        x['mesmo_valor'] = [n['chave'] for n in c if mv(n)]

    def j_nota(n):
        fs = [docs[i] for i in n['filhos']]
        return {'chave': n['chave'], 'lanc': n['lanc'], 'ev': n['ev'], 'classe': n['classe'], 'natureza': n['natureza'],
                'cnpj': n['cnpj'], 'forn': n['forn'], 'nf': n['nf'] or None, 'data': _iso(n['_d']), 'mes': _mes(n['_d']),
                'comp': n['comp'], 'v': round(n['v'], 2), 'hist': n['hist'], 'placa_hist': n['placa_hist'],
                'situacao': n['situacao'], 'marca': n['marca'], 'fleet': round(sum(f['v'] for f in fs), 2),
                'filhos': n['filhos'], 'placas': sorted({p for f in fs for p in f['placas']}),
                'nfe': n['nfe'], 'nfe_como': n['nfe_como'],
                'placa_nf': nfes[n['nfe']]['placas'] if n['nfe'] else [],
                'candidatos': cand_n.get(n['chave'], [])}

    def j_doc(f):
        return {'id': f['id'], 'tipo': f['tipo'], 'cnpj': f['cnpj'], 'forn': f['forn'], 'nf': f['nf'] or None,
                'data': _iso(f['_d']), 'mes': _mes(f['_d']), 'v': round(f['v'], 2), 'itens': f['itens'],
                'servicos': sorted(set(f['servicos'])), 'placas': sorted(f['placas']), 'situacao': f['situacao'],
                'marca': f['marca'], 'auto_interno': f['interno'], 'par': f['par'], 'como': f['como'], 'nfe': f['nfe'],
                'candidatos': cand_f.get(f['id'], [])}

    def j_nfe(x):
        j = {k: (round(v, 2) if isinstance(v, float) else v) for k, v in x.items() if not k.startswith('_')}
        j.update(data=_iso(x['_d']), mes=_mes(x['_d']), sem_477=x['chave'] in sem, marca=marcas.get(x['chave']))
        return j
    sem = set(sem_477)

    def j_serv(s):
        return {k: v for k, v in s.items() if not k.startswith('_')}

    meses = sorted({m for m in [_mes(n['_d']) for n in notas.values()] + [s['mes'] for s in servicos.values()]
                    + [_mes(x['_d']) for x in nfes.values()]
                    if m and m <= _mes(hoje)})
    return {'ok': True, 'gerado': f'{datetime.now():%Y-%m-%d %H:%M}', 'inicio': _iso(inicio), 'meses': meses,
            'parametros': {'janela_valor': JANELA_VALOR, 'janela_parte': JANELA_PARTE, 'janela_mo': JANELA_MO,
                           'tol_valor': TOL_VALOR, 'tol_fecha': TOL_FECHA,
                           'eventos': {k: f'{c.lower()} {t}' for k, (c, t) in EVENTOS.items()}},
            'veiculos': sorted(veiculos.values(), key=lambda v: v['placa']),
            'servicos': sorted((j_serv(s) for s in servicos.values()), key=lambda s: (s['data'] or '', s['ime'])),
            'notas': sorted((j_nota(n) for n in notas.values()), key=lambda n: (n['data'] or '', n['chave'])),
            'docs': sorted((j_doc(f) for f in docs.values()), key=lambda f: (f['data'] or '', f['id'])),
            'nfes': {k: j_nfe(x) for k, x in nfes.items()}, 'nfe_ok': 'nfe_cab' in r,
            'nfe_vista': r.get('nfe_vista')}


# ───────────────────────────── banco (o que a pessoa decidiu) ─────────────────────────────
DDL = """
CREATE TABLE IF NOT EXISTS manutencao_vinculo (
    chave_477  TEXT NOT NULL,
    doc_fleet  TEXT NOT NULL,
    acao       TEXT NOT NULL,
    quem       TEXT,
    quando     TIMESTAMP NOT NULL DEFAULT now(),
    PRIMARY KEY (chave_477, doc_fleet)
);
CREATE TABLE IF NOT EXISTS manutencao_marca (
    chave   TEXT PRIMARY KEY,
    marca   TEXT NOT NULL,
    obs     TEXT,
    quem    TEXT,
    quando  TIMESTAMP NOT NULL DEFAULT now()
)
"""
_DDL_OK = False
MARCAS = {'nao_aplica', 'interno', 'nao_interno'}


def _garantir(conn):
    global _DDL_OK
    if _DDL_OK:
        return
    import ddl_seguro
    with conn.cursor() as cur:
        ddl_seguro.garantir(cur, DDL)
    conn.commit()
    _DDL_OK = True


def decisoes(get_db):
    """(vínculos, marcas) gravados pela tela."""
    conn = get_db()
    try:
        _garantir(conn)
        with conn.cursor() as cur:
            cur.execute('SELECT chave_477, doc_fleet, acao FROM manutencao_vinculo ORDER BY quando')
            vinc = [tuple(r) for r in cur.fetchall()]
            cur.execute('SELECT chave, marca FROM manutencao_marca')
            return vinc, dict(cur.fetchall())
    finally:
        conn.close()


def gravar(get_db, b, quem):
    """Uma ação da tela. Devolve None ou a mensagem de erro."""
    acao = b.get('acao')
    chave = str(b.get('chave') or '').strip()
    docs_ = [str(d) for d in (b.get('docs') or []) if str(d).strip()]
    conn = get_db()
    try:
        _garantir(conn)
        with conn.cursor() as cur:
            if acao in ('vincular', 'recusar'):
                if not chave or not docs_:
                    return 'informe a nota e o documento'
                for d in docs_:
                    if acao == 'vincular':                     # um documento vale para uma nota só
                        cur.execute("DELETE FROM manutencao_vinculo WHERE doc_fleet = %s AND acao = 'vincular'", (d,))
                    cur.execute("""INSERT INTO manutencao_vinculo (chave_477, doc_fleet, acao, quem, quando)
                                   VALUES (%s, %s, %s, %s, now())
                                   ON CONFLICT (chave_477, doc_fleet) DO UPDATE SET acao = EXCLUDED.acao,
                                     quem = EXCLUDED.quem, quando = now()""", (chave, d, acao, quem))
            elif acao == 'desfazer':
                if not chave or not docs_:
                    return 'informe a nota e o documento'
                cur.execute('DELETE FROM manutencao_vinculo WHERE chave_477 = %s AND doc_fleet = ANY(%s)', (chave, docs_))
            elif acao == 'marcar':
                marca = b.get('marca')
                if not chave:
                    return 'informe a chave'
                if not marca:
                    cur.execute('DELETE FROM manutencao_marca WHERE chave = %s', (chave,))
                elif marca not in MARCAS:
                    return 'marca desconhecida'
                else:
                    cur.execute("""INSERT INTO manutencao_marca (chave, marca, obs, quem, quando)
                                   VALUES (%s, %s, %s, %s, now())
                                   ON CONFLICT (chave) DO UPDATE SET marca = EXCLUDED.marca, obs = EXCLUDED.obs,
                                     quem = EXCLUDED.quem, quando = now()""",
                                (chave, marca, (b.get('obs') or '').strip() or None, quem))
            else:
                return 'ação desconhecida'
        conn.commit()
        return None
    finally:
        conn.close()


# ───────────────────────────── Excel ─────────────────────────────
ROT_SIT = {'conciliado': 'Conciliado', 'parcial': 'Parcial', 'sugestao': 'Sugestão', 'falta': 'Falta no Fleetcon',
           'nao_aplica': 'Não se aplica', 'casado': 'Casado', 'interno': 'Interno', 'sem_par': 'Só no Fleetcon'}


def exportar_xlsx(d, chaves=None, docs_ids=None, nfes_ids=None):
    """Notas do 477 (`chaves`), documentos do Fleetcon (`docs_ids`) e/ou NF-e sem 477 (`nfes_ids`), na ordem da
    tela. Notas e NF-e levam uma aba com os itens das NF-e — é a lista para lançar as peças no Fleetcon."""
    from io import BytesIO
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    wb = Workbook()
    azul = PatternFill('solid', fgColor='1F4E78')

    def aba(ws, cab, linhas, larg):
        ws.append(cab)
        for c in ws[1]:
            c.font, c.fill = Font(bold=True, color='FFFFFF'), azul
        for r in linhas:
            ws.append(r)
        for i, w in enumerate(larg):
            ws.column_dimensions[chr(65 + i)].width = w
        ws.freeze_panes = 'A2'
        ws.auto_filter.ref = ws.dimensions
        for row in ws.iter_rows(min_row=2):
            for c in row:
                if isinstance(c.value, date):
                    c.number_format = 'DD/MM/YYYY'
                elif isinstance(c.value, float):
                    c.number_format = '#,##0.00'

    def itens_nfe(wb, pares):
        if not pares:
            return
        aba(wb.create_sheet('Itens das NF-e'),
            ['Emissão', 'Fornecedor', 'NF', 'Placa na NF-e', 'Tipo (477)', 'Situação', 'Item', 'Código', 'Descrição',
             'Un', 'Qtd', 'Valor unit.', 'Desconto', 'Valor do item', 'NCM', 'Pedido', 'Chave NF-e'],
            [[_d(x['data']), x['forn'], x['numero'], ', '.join(x['placas']),
              f"{n['classe'].lower()} {n['natureza']}" if n else None, ROT_SIT[n['situacao']] if n else 'Sem 477',
              i['n'], i['cod'], i['desc'], i['un'], i['qt'], i['vu'], i['vdesc'], i['v'], i['ncm'], i['ped'], x['chave']]
             for x, n in pares for i in x['itens']],
            [11, 30, 10, 13, 15, 16, 6, 14, 50, 6, 8, 11, 10, 12, 11, 12, 46])

    ws = wb.active
    feito = False
    if chaves is not None:
        por = {n['chave']: n for n in d['notas']}
        ns = [por[k] for k in dict.fromkeys(chaves) if k in por]
        ws.title = 'Notas do 477'
        X = d.get('nfes') or {}
        aba(ws, ['Data da NF', 'Competência', 'Tipo', 'Fornecedor', 'CNPJ', 'NF', 'Valor 477', 'No Fleetcon',
                 'Diferença', 'Situação', 'Placas (Fleetcon)', 'Placa na NF-e', 'Placa no histórico', 'Km na NF-e',
                 'Itens da NF-e', 'Lançamento', 'Histórico', 'Chave NF-e'],
            [[_d(n['data']), n['comp'], f"{n['classe'].lower()} {n['natureza']}", n['forn'], n['cnpj'], n['nf'],
              n['v'], n['fleet'] or None, round(n['v'] - n['fleet'], 2) if n['fleet'] else None, ROT_SIT[n['situacao']],
              ', '.join(n['placas']), ', '.join(n['placa_nf']), ', '.join(n['placa_hist']),
              (X.get(n['nfe']) or {}).get('km'), len((X.get(n['nfe']) or {}).get('itens') or []) or None,
              n['lanc'], n['hist'], n['nfe']] for n in ns],
            [11, 11, 15, 32, 16, 10, 12, 12, 11, 16, 16, 14, 16, 11, 9, 14, 60, 46])
        itens_nfe(wb, [(X[n['nfe']], n) for n in ns if n['nfe'] in X])
        feito = True
    if nfes_ids is not None:
        X = d.get('nfes') or {}
        xs = [X[k] for k in dict.fromkeys(nfes_ids) if k in X]
        ws = wb.create_sheet('NF-e sem 477') if feito else ws
        ws.title = 'NF-e sem 477'
        aba(ws, ['Emissão', 'Fornecedor', 'CNPJ', 'NF', 'Valor da NF', 'Placa na NF-e', 'Km', 'OS citada', 'Situação',
                 'Informações complementares', 'Chave NF-e'],
            [[_d(x['data']), x['forn'], x['cnpj'], x['numero'], x['v_nf'], ', '.join(x['placas']), x['km'], x['os'],
              'Não se aplica' if x.get('marca') == 'nao_aplica' else 'Sem lançamento no 477', x['inf_cpl'], x['chave']]
             for x in xs],
            [11, 32, 16, 10, 12, 14, 10, 10, 20, 70, 46])
        itens_nfe(wb, [(x, None) for x in xs])
        feito = True
    if docs_ids is not None:
        por = {f['id']: f for f in d['docs']}
        fs = [por[k] for k in dict.fromkeys(docs_ids) if k in por]
        ws = wb.create_sheet('Fleetcon') if feito else ws
        ws.title = 'Fleetcon'
        aba(ws, ['Data', 'Tipo', 'Fornecedor', 'CNPJ', 'NF', 'Valor', 'Situação', 'Placas', 'Itens'],
            [[_d(f['data']), f['tipo'], f['forn'], f['cnpj'], f['nf'], f['v'], ROT_SIT[f['situacao']],
              ', '.join(f['placas']), '; '.join(i['desc'] or '' for i in f['itens'])[:500]] for f in fs],
            [11, 20, 30, 16, 10, 12, 14, 20, 80])
    out = BytesIO()
    wb.save(out)
    out.seek(0)
    return out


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


def linhas_nfe(get_db, desde):
    """NF-e do robô do 695 (Postgres, mesmo banco da TA). Sem as tabelas (robô ainda não rodou) → None."""
    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT to_regclass('nfe_despesas_695'), to_regclass('nfe_despesas_695_itens')")
            if not all(cur.fetchone()):
                return None
            cur.execute("""SELECT chave, numero, serie, nat_op, emissao_data, emit_doc, emit_nome, emit_fantasia, emit_uf,
                                  v_prod, v_desc, v_frete, v_seg, v_outro, v_ipi, v_st, v_nf, inf_cpl
                             FROM nfe_despesas_695 WHERE emissao_data >= %s""", (desde,))
            cols = [c[0] for c in cur.description]
            cab = [dict(zip(cols, r)) for r in cur.fetchall()]
            cur.execute("""SELECT i.chave, i.n_item, i.cprod, i.xprod, i.ncm, i.ucom, i.qcom, i.vuncom, i.vprod, i.vdesc,
                                  i.vfrete, i.vseg, i.voutro, i.vipi, i.xped, i.infadprod
                             FROM nfe_despesas_695_itens i JOIN nfe_despesas_695 n USING (chave)
                            WHERE n.emissao_data >= %s""", (desde,))
            cols = [c[0] for c in cur.description]
            itens = [dict(zip(cols, r)) for r in cur.fetchall()]
            cur.execute('SELECT max(vista_em) FROM nfe_despesas_695')
            vista = cur.fetchone()[0]
        return {'nfe_cab': cab, 'nfe_itens': itens, 'nfe_vista': f'{vista:%Y-%m-%d %H:%M}' if vista else None}
    finally:
        conn.close()


def linhas_bi(dax_fleet, dax_477, dax_op, get_db=None):
    """Fleetcon, 477 (desde o 1º lançamento do Fleetcon), tipo do veículo no 045 e as NF-e do 695. 10 min de cache."""
    def gerar():
        fl = {k: dax_fleet(q) for k, q in consultas_fleetcon().items()}
        ini = inicio_fleetcon(fl)
        r = {'fleetcon': fl, '477': dax_477(consulta_477(ini)), '045': dax_op(consulta_045())}
        nfe = linhas_nfe(get_db, ini) if get_db else None
        if nfe:
            r.update(nfe)
            r['477_chaves'] = dax_477(consulta_477_chaves(ini))
        return r
    return _cache('bi', gerar)


def registrar(app, page_required, dax_fleet, dax_477, dax_op, get_db):
    import json
    from flask import jsonify, request, send_file, send_from_directory, session

    def dados():
        vinc, marcas = decisoes(get_db)
        return montar(linhas_bi(dax_fleet, dax_477, dax_op, get_db), vinc, marcas)

    @app.route('/manutencao')
    @page_required('manutencao')
    def manutencao_page():
        return send_from_directory('.', 'manutencao.html')

    @app.route('/api/manutencao')
    @page_required('manutencao')
    def api_manutencao():
        try:
            if request.args.get('recarregar'):
                with _TRAVA:
                    _CACHE.clear()
            return jsonify(dados())
        except Exception as e:
            return jsonify({'ok': False, 'error': str(e)}), 500

    @app.route('/api/manutencao/acao', methods=['POST'])
    @page_required('manutencao')
    def api_manutencao_acao():
        b = request.get_json(silent=True) or {}
        quem = session.get('nome') or str(session.get('user_id') or '')
        erro = gravar(get_db, b, quem)
        if erro:
            return jsonify({'ok': False, 'error': erro}), 400
        return jsonify({'ok': True})

    @app.route('/api/manutencao/xlsx', methods=['POST'])
    @page_required('manutencao')
    def api_manutencao_xlsx():
        try:
            chaves = json.loads(request.form['chaves']) if request.form.get('chaves') else None
            docs_ = json.loads(request.form['docs']) if request.form.get('docs') else None
            nfes_ = json.loads(request.form['nfes']) if request.form.get('nfes') else None
            if chaves is None and docs_ is None and nfes_ is None:
                return jsonify({'ok': False, 'error': 'nada para exportar'}), 400
            out = exportar_xlsx(dados(), chaves, docs_, nfes_)
        except Exception as e:
            return jsonify({'ok': False, 'error': str(e)}), 500
        return send_file(out, as_attachment=True, download_name=f'manutencao_{date.today():%Y-%m-%d}.xlsx',
                         mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
