# -*- coding: utf-8 -*-
"""Descargas Nestlé (5100) — 5ª aba do CRM - Documentos: a conferência das descargas da Nestlé pagas a
terceiro.

Cada linha é um lançamento do 477 no evento 5100 (CARGA E DESCARGA C/ TERCEIROS) desde DESDE cujo CT-e
é da NESTLÉ/Garoto (tomador do CT-e). O CRM usava o relatório da segunda-feira (relatorio_5100), com
todos os clientes, para ver o que já tinha comprovante; ela só cobra a Nestlé (pedido de 21/10/2026).

Como se acha o CT-e da carga (e por ele, que é da Nestlé):
  1. a NF escrita no histórico, com a régua do relatório (`relatorio_5100.escolher_cte`);
  2. sem NF, o nº da carga Nestlé (B10…: "CARREGAMENTO NESTLE B101234567 - PIX …") na observação dos
     CT-e da Nestlé — fica o CT-e principal da carga (não o complemento), o mais perto da despesa;
  3. a NF casou com CT-e de OUTRO cliente mas o histórico diz Nestlé (NF de mesmo número): procura de
     novo só entre os CT-e da Nestlé;
  4. o histórico cita Nestlé/Garoto e nada leva ao CT-e: entra "sem CT-e", para ela digitar.
Medido em 2026 (21/10): 269 lançamentos da Nestlé — 157 pela NF, 85 pelo B10, 27 só pelo nome.

É a conferência do relatório (pedido de 26/10/2026): ela valida cada lançamento e o farol vai de
vermelho para verde (marcação `validado`, com quem e quando no histórico); onde nada leva ao CT-e, ela
o digita em "CT-e (à mão)". A cobrança — ticket FSC, OC, CT-e complementar — é o Custo extra da aba
Nestlé, preenchido à mão: a 1ª versão casava o complemento sozinha, mas o que a operação emite nem
sempre é o do ticket dela.
"""
import os
import re
import threading
import time
from datetime import date, datetime, timedelta

import crm_documentos as crm
import relatorio_5100 as r5

DESDE = date.fromisoformat(os.getenv('CRM_DESCARGAS_DESDE', '2026-01-01'))
EVENTO = r5.EVENTO
SITUACOES = {s['id']: s for s in crm.DESCARGAS['situacoes']}

_D = "'public consulta_despesas_477'"
_T = "'public conhecimentos_emitidos'"
COLS_477 = ('emissao', 'uni', 'numlancto', 'parcela', 'nome_fornecedor', 'nome_favorecido', 'vlr_final',
            'historico_despesa', 'nfiscal', 'vencimen', 'data_pgto', 'sit_des', 'data_importacao')

# a carga da Nestlé (shipment): B + 9 dígitos, B101234567
RE_B10 = re.compile(r'\bB\s?(\d{9})\b', re.I)
RE_NESTLE = re.compile(r'NESTL|GAROTO', re.I)
NESTLE_RAIZES = set(crm.CARTEIRAS['nestle']['raizes'])


def _iso(v):
    return str(v)[:10] if v else None


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def eh_nestle(c):
    return str((c or {}).get('pag') or '')[:8] in NESTLE_RAIZES


def cargas_b10(texto):
    """Texto → as cargas Nestlé citadas ('B101234567'), sem repetir."""
    return list(dict.fromkeys('B' + n for n in RE_B10.findall(str(texto or '').upper())))


def chave_lancamento(d):
    """O lançamento do 477 → chave da marcação. uni + lançamento + parcela é único (1.947 de 1.947)."""
    n = str(d.get('numlancto') or '').strip()
    n = str(int(float(n))) if re.fullmatch(r'\d+(\.0+)?', n) else n
    p = str(d.get('parcela') or '').strip()
    p = str(int(float(p))) if re.fullmatch(r'\d+(\.0+)?', p) else p
    return f"L477-{str(d.get('uni') or '').strip()}-{n}-{p}"


def indices(ce):
    """CT-e (todos os clientes) → índices: por CTRC, por NF (régua do relatório; e só os da Nestlé) e
    por carga B10 (só Nestlé)."""
    por_ctrc, b10 = {}, {}
    for c in ce:
        k = crm.chave_ctrc(c.get('ctrc'))
        if not k:
            continue
        por_ctrc[k] = c
        if eh_nestle(c):
            for b in cargas_b10(c.get('obs')):
                b10.setdefault(b, []).append(c)
    return {'por_ctrc': por_ctrc, 'por_nf': r5.indexar_ctes(ce), 'b10': b10,
            'por_nf_nestle': r5.indexar_ctes([c for c in ce if eh_nestle(c)])}


def _escolha_b10(cands, emissao, base, b):
    """Os CT-e da Nestlé com a carga B10 -> o principal (não complemento nem nota), emitido antes ou no
    dia da despesa e o mais perto; na mesma forma do `relatorio_5100.escolher_cte`."""
    vistos = {crm.chave_ctrc(c['ctrc']): c for c in cands}
    princ = [c for c in vistos.values() if not str(c.get('doc') or '').upper().startswith(('COMPLEMENTAR', 'SUBC'))] \
        or list(vistos.values())
    dd = _iso(emissao) or '9999'
    antes = sorted([c for c in princ if (_iso(c.get('emissao')) or '') <= dd], key=lambda c: _iso(c.get('emissao')) or '')
    esc = antes[-1] if antes else min(princ, key=lambda c: _iso(c.get('emissao')) or '')
    k = crm.chave_ctrc(esc['ctrc'])
    # o complemento da carga não entra em "outros": não é outra carga
    outros = [crm.chave_ctrc(c['ctrc']) for c in princ if crm.chave_ctrc(c['ctrc']) != k]
    return dict(base, cte=k, cte_numero=esc.get('cte_num') or '', cte_remetente=esc.get('cli_rem') or '',
                cte_emissao=_iso(esc.get('emissao')) or '', cte_outros=', '.join(outros),
                cte_criterio=f'pela carga {b}' + (f' ({len(princ)} CT-e da Nestlé com ela)' if len(princ) > 1 else ''))


def cte_nestle(historico, emissao, idx):
    """Histórico do lançamento -> (escolha no formato de `escolher_cte`, é da Nestlé?). Ver o cabeçalho."""
    auto = r5.escolher_cte(historico, emissao, idx['por_nf'])
    c = idx['por_ctrc'].get(crm.chave_ctrc(auto['cte']))
    if c and eh_nestle(c):
        return auto, True
    for b in cargas_b10(historico):
        if idx['b10'].get(b):
            return _escolha_b10(idx['b10'][b], emissao, auto, b), True
    if RE_NESTLE.search(str(historico or '')):
        alt = r5.escolher_cte(historico, emissao, idx['por_nf_nestle'])
        if alt['cte']:
            return dict(alt, cte_criterio=alt['cte_criterio'] + ' — só entre os CT-e da Nestlé (a NF também é de outro cliente)'), True
        return dict(auto, cte='', cte_numero='', cte_outros='', cte_remetente='', cte_emissao='',
                    cte_criterio='o histórico cita a Nestlé, mas sem NF nem carga B10 que leve ao CT-e'), True
    return auto, False


def situacao_linha(campos, tem_cte):
    """"Não tratar" e farol verde (marcados por ela) vencem; senão "sem CT-e" ou "a validar". Função pura."""
    if campos.get('validado') == 'NAO_TRATAR':
        return 'nao_tratar'
    if campos.get('validado'):
        return 'validado'
    return 'pendente' if tem_cte else 'sem_cte'


def montar(dd, marc, hoje=None):
    """Lançamentos do 5100 da Nestlé + marcações -> linhas da tela (os nomes que a tela genérica usa:
    chave, ctrc, cte, nf, obs, frete = o valor pago ao terceiro, emissao, idade, aberto, campos…)."""
    hoje = hoje or crm.hoje_brt()
    idx = dd['idx']
    linhas = []
    for d in dd['desp']:
        chave = chave_lancamento(d)
        m = marc.get(chave) or {}
        campos = m.get('campos') or {}
        auto, da_nestle = cte_nestle(d.get('historico_despesa'), d.get('emissao'), idx)
        manual = crm.chave_ctrc(campos.get('cte_manual'))
        if not (da_nestle or manual):                # outro cliente: não é desta aba
            continue
        ctrc = manual or crm.chave_ctrc(auto['cte']) or None
        o = idx['por_ctrc'].get(ctrc) or {}
        sit = situacao_linha(campos, bool(ctrc))
        em = _iso(d.get('emissao'))
        cte_num = str((o.get('cte_num') if manual else auto['cte_numero']) or '').strip()
        linhas.append({
            'chave': chave, 'emissao': em, 'idade': (hoje - date.fromisoformat(em)).days if em else None,
            'uni': d.get('uni'), 'lancto': f"{chave.split('-')[2]}/{chave.split('-')[3]}",
            'fornecedor': d.get('nome_fornecedor'), 'favorecido': d.get('nome_favorecido'),
            'frete': _num(d.get('vlr_final')), 'obs': d.get('historico_despesa'),
            'nf': auto['nf_historico'] or None, 'nf_despesa': d.get('nfiscal'),
            'vencimento_despesa': _iso(d.get('vencimen')), 'pago_terceiro': _iso(d.get('data_pgto')),
            'ctrc': ctrc, 'cte': int(cte_num) if cte_num.isdigit() else None, 'cte_manual': bool(manual),
            'cte_outros': '' if manual else auto['cte_outros'],
            'cte_criterio': 'digitado à mão' if manual else auto['cte_criterio'],
            'cte_emissao': _iso(o.get('emissao')) or auto['cte_emissao'] or None,
            'remetente': o.get('cli_rem') or auto['cte_remetente'] or None,
            'pagador': o.get('pagador'), 'cnpj': o.get('pag'),
            'destinatario': o.get('dest'), 'destino': '/'.join(x for x in (o.get('cid_d'), o.get('uf_d')) if x) or None,
            'transporte': ', '.join(cargas_b10(d.get('historico_despesa')) or cargas_b10(o.get('obs'))) or None,
            'carteira': crm.carteira_da_raiz(str(o.get('pag') or '')[:8]) if o else None,
            'situacao': sit, 'aberto': SITUACOES[sit]['aberto'],
            'campos': campos, 'atualizado': m.get('atualizado'), 'por': m.get('por'), 'editado': bool(m.get('editado')),
            # o que a tela das carteiras espera em toda linha
            'etapa': None, 'diverg': [], 'novo': False, 'manual': False, 'ssw': None,
        })
    linhas.sort(key=lambda x: (x['emissao'] or '', x['chave']), reverse=True)
    return linhas


def anexar_custos(linhas, marc_nestle):
    """Custo extra na linha da descarga (pedido de 09/11/2026). O custo mora no CT-e da aba Nestlé
    (`marc_nestle`, chave = CTRC); cada um lançado daqui leva o lançamento em `lanc`. A linha mostra em
    `campos.custos` só os DESTE lançamento — o CT-e pode ter duas descargas — e em `custos_outros` os
    demais do CT-e (lançados na aba Nestlé ou em outra descarga), só para ver. `custo_ok`: há CT-e e
    ele é da carteira Nestlé (o CT-e à mão pode ser de outro cliente). Muda as linhas no lugar."""
    for l in linhas:
        ctrc = l.get('ctrc')
        l['custo_ok'] = bool(ctrc) and l.get('carteira') == 'nestle'
        lista = ((marc_nestle.get(ctrc) or {}).get('campos') or {}).get('custos') if l['custo_ok'] else None
        lista = lista if isinstance(lista, list) else []
        meus = [x for x in lista if x.get('lanc') == l['chave']]
        l['campos'] = dict(l.get('campos') or {}, custos=meus or None)
        l['custos_outros'] = [x for x in lista if x.get('lanc') != l['chave']]
    return linhas


def mesclar_custos(atual, chave, novos):
    """A lista do CT-e na aba Nestlé + os custos que a tela da descarga `chave` mandou → a lista nova.
    Troca só os desta descarga; os da aba Nestlé e os de outra descarga ficam como estão."""
    fica = [x for x in (atual or []) if x.get('lanc') != chave]
    return fica + [dict(x, lanc=chave) for x in (novos or [])]


def resumo(linhas):
    """Para a aba: o que ela ainda não validou (farol vermelho)."""
    ab = [l for l in linhas if l['aberto']]
    return {'abertos': len(ab), 'valor': round(sum(l['frete'] for l in ab), 2), 'rotulo': 'a validar'}


# ── Fonte (Power BI) ─────────────────────────────────────────────────────────

def _d(x):
    return f'DATE({x.year},{x.month},{x.day})'


def buscar(dax_dre, dax_op, hoje=None):
    """477 do 5100 (dataset do DRE) + 455 de TODOS os clientes (dataset principal), mês a mês: a NF do
    histórico pode cair em CT-e de qualquer cliente, e só o tomador diz se é Nestlé. A consulta do BI
    corta em 15 MiB e quem chama tem de levantar erro quando corta."""
    hoje = hoje or crm.hoje_brt()
    desp = dax_dre(f'EVALUATE SELECTCOLUMNS(FILTER(ALL({_D}), {_D}[evento]="{EVENTO}" && '
                   f'{_D}[emissao] >= {_d(DESDE)} && {_D}[emissao] < {_d(hoje + timedelta(days=1))}), '
                   + ', '.join(f'"{c}",{_D}[{c}]' for c in COLS_477) + ')')
    ce = []
    a = (DESDE - timedelta(days=r5.FOLGA_CTE_DIAS)).replace(day=1)
    while a <= hoje:
        b = (a.replace(day=28) + timedelta(days=4)).replace(day=1)
        ce += dax_op(f'EVALUATE SELECTCOLUMNS(FILTER(ALL({_T}), {_T}[data_emissao] >= {_d(a)} && '
                     f'{_T}[data_emissao] < {_d(b)}), "ctrc",{_T}[serie_numero_ctrc], "cte_num",{_T}[serie_numero_cte], '
                     f'"nf",{_T}[numero_nota_fiscal], "cli_rem",{_T}[cliente_remetente], "emissao",{_T}[data_emissao], '
                     f'"pag",{_T}[cnpj_pagador], "pagador",{_T}[cliente_pagador], "doc",{_T}[tipo_documento], '
                     f'"frete",{_T}[valor_frete], "baixa",{_T}[tipo_baixa], "liq",{_T}[data_liquidacao], '
                     f'"dest",{_T}[cliente_destinatario], "cid_d",{_T}[cidade_destinatario], "uf_d",{_T}[uf_destinatario], '
                     f'"obs",LEFT({_T}[observacao], 300))')
        a = b
    return {'desp': desp, 'idx': indices(ce), 'n_ce': len(ce),
            'lido_477': max((_iso(x.get('data_importacao')) for x in desp if x.get('data_importacao')), default=None),
            'lido_em': datetime.now(crm.BRT).strftime('%d/%m/%Y %H:%M')}


_CACHE = {'v': None, 'ts': 0.0}
_TRAVA = threading.Lock()
CACHE_S = 600


def dados(dax_dre, dax_op, forcar=False):
    """`buscar` com cache de 10 min (como o das carteiras)."""
    with _TRAVA:
        if not forcar and _CACHE['v'] is not None and time.time() - _CACHE['ts'] < CACHE_S:
            return _CACHE['v']
        v = buscar(dax_dre, dax_op)
        _CACHE.update(v=v, ts=time.time())
        return v


def cache_quente():
    """Os dados se já foram lidos há menos de 10 min (para o resumo da aba sem ir ao BI), senão None."""
    return _CACHE['v'] if _CACHE['v'] is not None and time.time() - _CACHE['ts'] < CACHE_S else None


# ── Excel ────────────────────────────────────────────────────────────────────

def _txt_custos(xs):
    """Os custos da descarga em uma célula: 'DESCARGA R$ 500,00 (EM ANDAMENTO) · …'."""
    def um(x):
        v = x.get('valor')
        val = f" R$ {v:,.2f}".replace(',', 'X').replace('.', ',').replace('X', '.') if isinstance(v, (int, float)) else ''
        return f"{x.get('tipo') or ''}{val}{' (' + x['status'] + ')' if x.get('status') else ''}"
    return ' · '.join(um(x) for x in (xs or [])) or None


def exportar_xlsx(linhas):
    import io
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter
    dt = lambda v: date.fromisoformat(v) if v and re.fullmatch(r'\d{4}-\d{2}-\d{2}', str(v)) else v
    cp = lambda k: (lambda l: l['campos'].get(k))
    cols = [('Emissão', lambda l: dt(l['emissao'])), ('Uni', lambda l: l['uni']), ('Lançamento', lambda l: l['lancto']),
            ('Fornecedor', lambda l: l['fornecedor']), ('Valor pago', lambda l: l['frete']),
            ('Histórico', lambda l: l['obs']), ('NF despesa', lambda l: l['nf_despesa']),
            ('NF (histórico)', lambda l: l['nf']), ('Transporte', lambda l: l['transporte']),
            ('CTRC', lambda l: l['ctrc']), ('Nº CT-e', lambda l: l['cte']), ('Tomador', lambda l: l['pagador']),
            ('Destinatário', lambda l: l['destinatario']), ('Destino', lambda l: l['destino']),
            ('Validação', lambda l: SITUACOES[l['situacao']]['rotulo']),
            ('CT-e (à mão)', cp('cte_manual')), ('Custo extra', lambda l: _txt_custos(l['campos'].get('custos'))),
            # anexado no Acompanhamento (03/12/2026): os nomes dos arquivos
            ('Comprovante descarga', lambda l: ' · '.join(a['nome'] for a in (l.get('anexos') or [])) or None),
            ('Anotação', cp('anotacao')),
            ('Como achou o CT-e', lambda l: l['cte_criterio'])]
    wb = Workbook()
    ws = wb.active
    ws.title = 'Descargas Nestle 5100'
    azul = PatternFill('solid', fgColor='1F4E78')
    for j, (cab, _) in enumerate(cols, start=1):
        c = ws.cell(row=1, column=j, value=cab)
        c.font = Font(bold=True, color='FFFFFF')
        c.fill = azul
    for i, l in enumerate(linhas, start=2):
        for j, (cab, f) in enumerate(cols, start=1):
            v = f(l)
            c = ws.cell(row=i, column=j, value=v)
            if isinstance(v, date):
                c.number_format = 'DD/MM/YYYY'
            elif cab == 'Valor pago':
                c.number_format = '#,##0.00'
    for j, (cab, _) in enumerate(cols, start=1):
        ws.column_dimensions[get_column_letter(j)].width = {'Histórico': 55, 'Fornecedor': 30, 'Destinatário': 30}.get(cab, 15)
    ws.freeze_panes = 'A2'
    ws.auto_filter.ref = f'A1:{get_column_letter(len(cols))}{max(1, len(linhas) + 1)}'
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
