# -*- coding: utf-8 -*-
"""ANTECIPAÇÃO DE TÍTULOS — os CT-e de alguns clientes no layout da planilha da antecipação (21/12/2026).

Pedido do usuário: uma aba no Financeiro que entrega, para mandar à antecipação, os CT-e emitidos no período de
clientes escolhidos, com ou sem fatura, numa planilha de 11 colunas:
CNPJ · SACADO · NºDOCUMENTO · DATA VENCIMENTO · VALOR · ENDEREÇO · BAIRRO · CIDADE · CEP · UF · CHAVE XML.
"Só entregar os dados": sem controle de lote nem aviso. (O modelo tinha E-MAIL e DESCONTO, sempre vazios: saíram em
22/12/2026 a pedido do usuário.)

De onde vem cada coluna (conferido no BI em 21/12/2026):
- CNPJ, SACADO, VALOR, CHAVE: o CT-e no 455 (`conhecimentos_emitidos`, dataset principal). Sacado = tomador
  (`cliente_pagador`, até 60 letras — no 441 o nome vem cortado em 30). Valor = `valor_frete` (o valor do CT-e).
- NºDOCUMENTO: o nº do CT-e (não o CTRC), pelas posições 26–34 da chave (bateu com `serie_numero_cte` em 100%).
- DATA VENCIMENTO: a fatura do CT-e no 441 — a em aberto (`faturas_441_abertas(_ctrcs)`, vale a data prorrogada)
  ou a já paga (`faturas_441(_ctrcs)`). CT-e ainda sem fatura sai sem vencimento.
- ENDEREÇO, BAIRRO, CIDADE, CEP, UF: o cadastro de cobrança do cliente no 441 (a fatura mais recente do mesmo
  CNPJ); só o 441 tem o CEP. Cliente sem fatura nenhuma: o endereço do pagador no 455, sem CEP.
Fica de fora: série UDS (serviço municipal, NFS-e — sem chave de CT-e), CT-e sem chave, valor zero (cortesia) e
cancelado.

Os clientes (22/12/2026, pedido do usuário): uma lista na própria tela (aba "Clientes da antecipação"), cada um
com a data de início — "a partir de amanhã vamos antecipar a Nestlé: marca a Nestlé e a data". Mora no banco
(`antecip_clientes`, com histórico em `antecip_clientes_hist`); o cliente é a raiz do CNPJ na régua do Faturamento
(raiz + GRUPOS_ECONOMICOS). Cada CT-e só entra a partir da data de início do cliente dele.
"""
import functools
import io
import re
from datetime import date, datetime, timedelta

# A semente da lista (21/12/2026, print do usuário: "fini", "doce mineiro", "jc macedo" — a FINI está no SSW como
# Sanchez Cano), gravada no banco na primeira vez; depois disso quem manda é a tela.
SEMENTE = {
    '03594123': ('Sanchez Cano (FINI)', date(2026, 12, 17)),
    '22335392': ('Doce Mineiro', date(2026, 12, 17)),
    '14998371': ('J Macedo', date(2026, 12, 17)),
}
CLIENTES = {r: n for r, (n, _) in SEMENTE.items()}     # só para os testes e as funções puras: a tela lê o banco
# A regra do vencimento (22/12/2026, usuário: "FINI, J Macedo, Doce Mineiro — 30 dias úteis"): prazo contado da
# EMISSÃO do CT-e, em dias úteis ou corridos; 'fatura' = o vencimento da fatura no 441 (como era). Por cliente, na
# aba Clientes da antecipação; cliente novo vem com o PADRÃO preenchido.
PRAZO_TIPOS = {'uteis': 'dias úteis', 'corridos': 'dias corridos', 'fatura': 'o da fatura'}
PRAZO_PADRAO = (30, 'uteis')
PRAZO_SEMENTE = {'03594123': (30, 'uteis'), '22335392': (30, 'uteis'), '14998371': (30, 'uteis')}
MAX_DIAS = 366                        # teto do período numa consulta
SERIES_FORA = ('UDS',)                # serviço municipal (NFS-e): não tem CT-e nem chave

COLUNAS = ['CNPJ', 'SACADO', 'NºDOCUMENTO', 'DATA VENCIMENTO', 'VALOR', 'ENDEREÇO', 'BAIRRO', 'CIDADE', 'CEP', 'UF',
           'CHAVE XML']
_LARGURAS = [18.5, 33.1, 16.4, 19.1, 16.5, 27.6, 30.1, 13.5, 12.6, 9.1, 51.9]      # as do modelo
_FMT_REAL = '_-"R$"\\ * #,##0.00_-;\\-"R$"\\ * #,##0.00_-;_-"R$"\\ * "-"??_-;_-@_-'


# ── formatos ─────────────────────────────────────────────────────────────────────────────────────────────
def so_digitos(v):
    return re.sub(r'\D', '', str(v if v is not None else ''))


def cnpj_fmt(v):
    """00.000.000/0000-00 (CPF: 000.000.000-00). Sem dígitos suficientes, o que veio."""
    d = so_digitos(v)
    if len(d) <= 11 and len(d) >= 9:
        d = d.zfill(11)
        return f'{d[:3]}.{d[3:6]}.{d[6:9]}-{d[9:]}'
    if 9 < len(d) <= 14:
        d = d.zfill(14)
        return f'{d[:2]}.{d[2:5]}.{d[5:8]}/{d[8:12]}-{d[12:]}'
    return str(v or '').strip()


def cep_fmt(v):
    d = so_digitos(v)
    return f'{d[:5]}-{d[5:]}' if len(d) == 8 else str(v or '').strip()


def numero_cte(chave, serie_numero=None):
    """O nº do CT-e: posições 26–34 da chave de 44 dígitos; sem chave, o `serie_numero_cte` (série × 10⁹ + nº)."""
    c = so_digitos(chave)
    if len(c) == 44:
        return int(c[25:34])
    try:
        n = int(float(serie_numero)) % 10 ** 9
        return n or None
    except (TypeError, ValueError):
        return None


def _txt(v):
    s = re.sub(r'\s+', ' ', str(v if v is not None else '').replace('\xa0', ' ')).strip()
    return s


def _dia(v):
    s = str(v or '')[:10]
    return s if re.match(r'\d{4}-\d{2}-\d{2}$', s) else None


def _num(v):
    try:
        return round(float(v or 0), 2)
    except (TypeError, ValueError):
        return 0.0


def _fatura(v):
    """O nº da fatura sem o dígito: a lista de CTRCs do 441 grava '1234567', a fatura '1234567-8'."""
    return _txt(v).split('-')[0]


def _ctrc(v):
    return re.sub(r'\s+', '', _txt(v)).upper()


def semente():
    """A lista inicial no formato da tela: {raiz: {'nome', 'desde' (ISO), 'prazo', 'prazo_tipo'}}."""
    return {r: {'nome': n, 'desde': d.isoformat(), 'prazo': PRAZO_SEMENTE.get(r, (None, 'fatura'))[0],
                'prazo_tipo': PRAZO_SEMENTE.get(r, (None, 'fatura'))[1]} for r, (n, d) in SEMENTE.items()}


# ── o vencimento pela regra (22/12/2026) ─────────────────────────────────────────────────────────────────
@functools.lru_cache(maxsize=32)
def feriados(ano):
    """Os feriados nacionais do ano (bancos fechados), os mesmos do calendário de pagamento (`calendario_pag.padrao`)
    — sem as vésperas de Natal e Ano Novo, que lá são decisão de não PAGAR (dia útil para o vencimento)."""
    import calendario_pag as cal
    return frozenset(d for d, desc in cal.padrao(ano).items() if not desc.startswith('Véspera'))


def dia_util(d):
    return d.weekday() < 5 and d not in feriados(d.year)


def somar_dias_uteis(d, n):
    """`n` dias úteis depois de `d` (o dia seguinte é o 1º que conta)."""
    while n > 0:
        d += timedelta(days=1)
        if dia_util(d):
            n -= 1
    return d


def regra_texto(c):
    c = c or {}
    t = c.get('prazo_tipo') or 'fatura'
    return PRAZO_TIPOS['fatura'] if t == 'fatura' or not c.get('prazo') else f"{c['prazo']} {PRAZO_TIPOS[t]} da emissão"


def vencimento_regra(emissao, c):
    """O vencimento pela regra do cliente (ISO) — None quando a regra é 'o da fatura' ou falta a emissão."""
    t, n = (c or {}).get('prazo_tipo') or 'fatura', (c or {}).get('prazo')
    e = _dia(emissao)
    if t == 'fatura' or not n or not e:
        return None
    d = date.fromisoformat(e)
    return (somar_dias_uteis(d, int(n)) if t == 'uteis' else d + timedelta(days=int(n))).isoformat()


def _cli(clientes):
    return semente() if clientes is None else clientes


def inicio_padrao(clientes=None, hoje=None):
    """A data inicial da tela: a menor data de início da lista, nunca depois de hoje (cliente incluído "a partir de
    amanhã" ainda não tem CT-e; lista vazia: hoje)."""
    hoje = hoje or date.today()
    ds = [c['desde'] for c in _cli(clientes).values() if c.get('desde')]
    return min(date.fromisoformat(min(ds)), hoje) if ds else hoje


def periodo(de=None, ate=None, hoje=None, clientes=None):
    """(início, fim) das datas de emissão do CT-e; padrão: da menor data de início da lista até hoje.
    Levanta ValueError se inválido. (Cada cliente ainda é cortado na própria data de início: `montar`.)"""
    hoje = hoje or date.today()
    try:
        ini = date.fromisoformat(de) if de else inicio_padrao(clientes, hoje)
        fim = date.fromisoformat(ate) if ate else hoje
    except ValueError:
        raise ValueError('Data inválida.')
    if fim < ini:
        raise ValueError('A data final é antes da inicial.')
    if (fim - ini).days > MAX_DIAS:
        raise ValueError(f'Período de no máximo {MAX_DIAS} dias.')
    return ini, fim


# ── consultas ao BI (DAX) ────────────────────────────────────────────────────────────────────────────────
_T455 = "'public conhecimentos_emitidos'"


def _lista_dax(valores):
    return '{' + ', '.join('"' + str(v).replace('"', '') + '"' for v in valores) + '}'


def _dax_data(d):
    return f'DATE({d.year},{d.month},{d.day})'


def raizes_dos_clientes(clientes=None, grupos=None):
    """As raízes de CNPJ que contam como os clientes da lista: a régua do Faturamento — a raiz e as raízes que o
    `GRUPOS_ECONOMICOS` (server.py) junta nela. Filial nova da mesma raiz já entra sozinha."""
    cl, grupos = _cli(clientes), grupos or {}
    return sorted(set(cl) | {r for r, g in grupos.items() if g in cl})


def cliente_da_raiz(raiz, grupos=None):
    """A raiz do cliente (a do grupo econômico, se houver)."""
    return (grupos or {}).get(raiz, raiz)


def dax_ctes(ini, fim, raizes=None):
    raizes = sorted(raizes or CLIENTES)
    t = _T455
    return (f'EVALUATE SELECTCOLUMNS(FILTER({t}, LEFT({t}[cnpj_pagador], 8) IN {_lista_dax(raizes)} && '
            f'{t}[data_emissao] >= {_dax_data(ini)} && {t}[data_emissao] < {_dax_data(fim + timedelta(days=1))}), '
            f'"ctrc", {t}[serie_numero_ctrc], "cte", {t}[serie_numero_cte], "chave", {t}[chave_cte], '
            f'"emissao", {t}[data_emissao], "cnpj", {t}[cnpj_pagador], "sacado", {t}[cliente_pagador], '
            f'"valor", {t}[valor_frete], "doc", {t}[tipo_documento], "baixa", {t}[tipo_baixa], '
            f'"end", {t}[endereco_pagador], "bairro", {t}[bairro_pagador], "cidade", {t}[cidade_pagador], '
            f'"uf", {t}[uf_pagador])')


def dax_faturas(tabela, raizes=None):
    """As faturas (em aberto: `faturas_441_abertas`; pagas: `faturas_441`) dos clientes — vencimento e endereço."""
    t = f"'public {tabela}'"
    return (f'EVALUATE SELECTCOLUMNS(FILTER({t}, LEFT({t}[cnpj_cpf], 8) IN {_lista_dax(sorted(raizes or CLIENTES))}), '
            f'"fatura", {t}[fatura], "cnpj", {t}[cnpj_cpf], "emissao", {t}[emissao], "venc", {t}[vencimen], '
            f'"end", {t}[endereco], "bairro", {t}[bairro], "cidade", {t}[cidade], "cep", {t}[cep], "uf", {t}[uf])')


def dax_ctrcs(tabela, ctrcs):
    """CTRC → fatura (`faturas_441_abertas_ctrcs` ou `faturas_441_ctrcs`), só dos CTRCs pedidos."""
    t = f"'public {tabela}'"
    return (f'EVALUATE SELECTCOLUMNS(FILTER({t}, {t}[ctrc] IN {_lista_dax(sorted(ctrcs))}), '
            f'"ctrc", {t}[ctrc], "fatura", {t}[fatura])')


def _sel_455(t):
    return (f'"ctrc", {t}[serie_numero_ctrc], "cte", {t}[serie_numero_cte], "chave", {t}[chave_cte], '
            f'"emissao", {t}[data_emissao], "cnpj", {t}[cnpj_pagador], "sacado", {t}[cliente_pagador], '
            f'"valor", {t}[valor_frete], "doc", {t}[tipo_documento], "baixa", {t}[tipo_baixa], '
            f'"end", {t}[endereco_pagador], "bairro", {t}[bairro_pagador], "cidade", {t}[cidade_pagador], '
            f'"uf", {t}[uf_pagador]')


def dax_por_ctrc(ctrcs):
    """Os CT-e do 455 pelos CTRCs, sem olhar a data — os importados da planilha (remendo de 22/12/2026)."""
    t = _T455
    return f'EVALUATE SELECTCOLUMNS(FILTER({t}, {t}[serie_numero_ctrc] IN {_lista_dax(sorted(ctrcs))}), {_sel_455(t)})'


def dax_por_numero(raizes, numeros):
    """Os CT-e do 455 dos clientes pelo nº do CT-e (posições 26–34 da chave), sem olhar a data."""
    t = _T455
    nums = sorted({str(int(n)).zfill(9) for n in numeros})
    return (f'EVALUATE SELECTCOLUMNS(FILTER({t}, LEFT({t}[cnpj_pagador], 8) IN {_lista_dax(sorted(raizes))} && '
            f'MID({t}[chave_cte], 26, 9) IN {_lista_dax(nums)}), {_sel_455(t)})')


def buscar(dax_op, dax_cont, ini, fim, clientes=None, grupos=None, extras=None):
    """Lê o BI: o 455 no dataset principal (`dax_op`) e o 441 no contábil (`dax_cont`). → dict cru.
    `grupos` = GRUPOS_ECONOMICOS (raiz → raiz do grupo), a régua do Faturamento. Lista vazia: nada a ler.
    `extras` = CTRCs que entram fora do período (os importados da planilha: `antecip_avulsos`)."""
    raizes = raizes_dos_clientes(clientes, grupos)
    if not raizes:
        return {'ctes': [], 'abertas_ctrcs': [], 'pagas_ctrcs': [], 'abertas': [], 'pagas': []}
    ctes = dax_op(dax_ctes(ini, fim, raizes))
    tem = {_ctrc(c.get('ctrc')) for c in ctes}
    falta = sorted({_ctrc(x) for x in (extras or [])} - tem)
    for i in range(0, len(falta), 400):
        ctes += dax_op(dax_por_ctrc(falta[i:i + 400]))
    lista = sorted({_ctrc(c.get('ctrc')) for c in ctes if c.get('ctrc')})
    ab_ct = pg_ct = []
    if lista:
        ab_ct, pg_ct = [], []
        for i in range(0, len(lista), 400):              # IN com lista grande: em fatias
            parte = lista[i:i + 400]
            ab_ct += dax_cont(dax_ctrcs('faturas_441_abertas_ctrcs', parte))
            pg_ct += dax_cont(dax_ctrcs('faturas_441_ctrcs', parte))
    return {'ctes': ctes, 'abertas_ctrcs': ab_ct, 'pagas_ctrcs': pg_ct,
            'abertas': dax_cont(dax_faturas('faturas_441_abertas', raizes)),
            'pagas': dax_cont(dax_faturas('faturas_441', raizes))}


# ── montagem ─────────────────────────────────────────────────────────────────────────────────────────────
def fora_motivo(c):
    """Por que o CT-e não entra (None = entra)."""
    if _ctrc(c.get('ctrc'))[:3] in SERIES_FORA:
        return 'serviço municipal (UDS)'
    if 'CANCEL' in _txt(c.get('baixa')).upper() or 'CANCEL' in _txt(c.get('doc')).upper():
        return 'cancelado'
    if len(so_digitos(c.get('chave'))) != 44:
        return 'sem chave de CT-e'
    if _num(c.get('valor')) <= 0:
        return 'valor zero'
    return None


def montar(dados, clientes=None, grupos=None, avulsos=None):
    """→ (linhas, fora). Uma linha por CT-e, na ordem: cliente, emissão, nº do CT-e. O cliente é o da régua
    do Faturamento (raiz + `grupos`); o CNPJ e o endereço são os da filial do CT-e. CT-e emitido antes da data de
    início do cliente dele, ou de cliente que saiu da lista, não entra (nem na lista de fora).
    `avulsos` = {ctrc: vencimento ISO ou None}, os importados da planilha: entram mesmo antes da data de início, e
    o vencimento da planilha (quando tem) vale sobre a regra."""
    cl = _cli(clientes)
    avulsos = avulsos or {}
    vistos = set()
    # fatura → (vencimento, situação); a em aberto vale sobre a paga (pode ter sido prorrogada)
    fat = {}
    for tipo, chave in (('paga', 'pagas'), ('aberta', 'abertas')):
        for f in dados.get(chave) or []:
            fat[_fatura(f.get('fatura'))] = {'venc': _dia(f.get('venc')), 'situacao': tipo,
                                             'fatura': _txt(f.get('fatura'))}
    ctrc_fat = {}
    for tipo, chave in (('paga', 'pagas_ctrcs'), ('aberta', 'abertas_ctrcs')):
        for r in dados.get(chave) or []:
            ctrc_fat[_ctrc(r.get('ctrc'))] = _fatura(r.get('fatura'))
    # endereço de cobrança por CNPJ: a fatura mais recente (em aberto ou paga)
    end = {}
    for f in sorted((dados.get('pagas') or []) + (dados.get('abertas') or []), key=lambda f: str(f.get('emissao') or '')):
        cn = so_digitos(f.get('cnpj')).zfill(14)
        if _txt(f.get('end')):
            end[cn] = f
    linhas, fora = [], []
    for c in dados.get('ctes') or []:
        raiz_cli = cliente_da_raiz(so_digitos(c.get('cnpj')).zfill(14)[:8], grupos)
        cli = cl.get(raiz_cli)
        ctrc = _ctrc(c.get('ctrc'))
        if ctrc in vistos:
            continue
        av = ctrc in avulsos
        if not cli or (not av and cli.get('desde') and (_dia(c.get('emissao')) or '') < cli['desde']):
            continue                      # cliente fora da lista, ou CT-e antes da data de início dele
        vistos.add(ctrc)
        mot = fora_motivo(c)
        if mot:
            fora.append({'ctrc': ctrc, 'motivo': mot, 'sacado': _txt(c.get('sacado')), 'emissao': _dia(c.get('emissao'))})
            continue
        cn = so_digitos(c.get('cnpj')).zfill(14)
        nf = ctrc_fat.get(ctrc)
        f = fat.get(nf) if nf else None
        e = end.get(cn)
        if e:
            ender = {'endereco': _txt(e.get('end')), 'bairro': _txt(e.get('bairro')), 'cidade': _txt(e.get('cidade')),
                     'cep': cep_fmt(e.get('cep')), 'uf': _txt(e.get('uf')).upper(), 'origem_end': 'cadastro de cobrança (441)'}
        else:
            ender = {'endereco': _txt(c.get('end')), 'bairro': _txt(c.get('bairro')), 'cidade': _txt(c.get('cidade')),
                     'cep': '', 'uf': _txt(c.get('uf')).upper(), 'origem_end': 'CT-e (455) — sem CEP'}
        linhas.append({
            'ctrc': ctrc, 'emissao': _dia(c.get('emissao')), 'tipo': _txt(c.get('doc')), 'baixa': _txt(c.get('baixa')),
            'raiz': raiz_cli, 'cliente': cli.get('nome') or '', 'desde_cliente': cli.get('desde'),
            'cnpj': cnpj_fmt(cn), 'sacado': _txt(c.get('sacado')),
            'cte': numero_cte(c.get('chave'), c.get('cte')), 'chave': so_digitos(c.get('chave')),
            'valor': _num(c.get('valor')), 'fatura': (f or {}).get('fatura') or (nf or ''),
            'situacao_fatura': (f or {}).get('situacao') or ('sem fatura' if not nf else 'fatura fora do 441'),
            # 22/12/2026: o vencimento vem da regra do cliente (prazo da emissão); regra "o da fatura" = o do 441
            'vencimento': vencimento_regra(c.get('emissao'), cli) or ((f or {}).get('venc') if (cli.get('prazo_tipo') or 'fatura') == 'fatura' else None),
            'vencimento_fatura': (f or {}).get('venc'), 'regra': regra_texto(cli), 'importado': av, **ender})
        if av and avulsos[ctrc]:                         # remendo de 22/12/2026: a data da planilha manda
            linhas[-1]['vencimento'], linhas[-1]['regra'] = avulsos[ctrc], 'da planilha importada'
    linhas.sort(key=lambda l: (l['cliente'], l['emissao'] or '', l['cte'] or 0))
    return linhas, fora


def resumo(linhas):
    por = {}
    for l in linhas:
        p = por.setdefault(l['raiz'], {'raiz': l['raiz'], 'cliente': l['cliente'], 'n': 0, 'valor': 0.0})
        p['n'] += 1
        p['valor'] = round(p['valor'] + l['valor'], 2)
    return {'n': len(linhas), 'valor': round(sum(l['valor'] for l in linhas), 2),
            'com_fatura': sum(1 for l in linhas if l['fatura']),
            'sem_fatura': sum(1 for l in linhas if not l['fatura']),
            'sem_vencimento': sum(1 for l in linhas if not l['vencimento']),
            'sem_cep': sum(1 for l in linhas if not l['cep']),
            'por_cliente': sorted(por.values(), key=lambda p: -p['valor'])}


# ── a planilha (layout da antecipação) ──────────────────────────────────────────────────────────────────
def planilha(linhas):
    """→ bytes do .xlsx no layout do modelo: aba Planilha1, as 11 colunas, cabeçalho em negrito, tudo centralizado.
    CNPJ, nº, CEP e chave como TEXTO (número perde o zero à esquerda e a chave de 44 dígitos vira notação
    científica); vencimento como data; valor em reais."""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font
    wb = Workbook()
    ws = wb.active
    ws.title = 'Planilha1'
    ws.append(COLUNAS)
    for i, c in enumerate(ws[1]):
        c.font = Font(name='Aptos Narrow', size=10, bold=True)
        c.alignment = Alignment(horizontal='center')
        ws.column_dimensions[c.column_letter].width = _LARGURAS[i]
    for l in linhas:
        venc = datetime.strptime(l['vencimento'], '%Y-%m-%d') if l.get('vencimento') else None
        ws.append([l['cnpj'], l['sacado'], str(l['cte'] or ''), venc, l['valor'], l['endereco'], l['bairro'],
                   l['cidade'], l['cep'], l['uf'], l['chave']])
        r = ws.max_row
        for col in 'ABCFGHIJK':
            ws[f'{col}{r}'].number_format = '@'
        ws[f'D{r}'].number_format = 'mm-dd-yy'          # o do modelo: o Excel mostra a data curta do Brasil
        ws[f'E{r}'].number_format = _FMT_REAL
        for cel in ws[r]:                                # 22/12/2026 (usuário): tudo centralizado
            cel.alignment = Alignment(horizontal='center')
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


# ── a lista de clientes da antecipação (banco) — 22/12/2026 ──────────────────────────────────────────────
# Uma linha por cliente (a raiz na régua do Faturamento), com a data de início e a regra do vencimento; tirar da
# lista é ativo = false (a linha fica, para o histórico). Toda mudança vai para o histórico com quem e quando.
DDL = """
CREATE TABLE IF NOT EXISTS antecip_clientes (
    raiz       VARCHAR(8) PRIMARY KEY,
    nome       VARCHAR(120) NOT NULL,
    desde      DATE NOT NULL,
    ativo      BOOLEAN NOT NULL DEFAULT TRUE,
    por        VARCHAR(80),
    em         TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS antecip_clientes_hist (
    id         BIGSERIAL PRIMARY KEY,
    raiz       VARCHAR(8) NOT NULL,
    nome       VARCHAR(120),
    acao       VARCHAR(12) NOT NULL,
    desde      DATE,
    por        VARCHAR(80),
    em         TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS ix_antecip_clientes_hist ON antecip_clientes_hist (em DESC);
"""
# 22/12/2026: a regra do vencimento. Coluna nova (a tabela pode já existir sem ela): prazo NULL = "o da fatura".
_COLS_REGRA = (('antecip_clientes', 'prazo', 'INTEGER'), ('antecip_clientes', 'prazo_tipo', 'VARCHAR(8)'),
               ('antecip_clientes_hist', 'prazo', 'INTEGER'), ('antecip_clientes_hist', 'prazo_tipo', 'VARCHAR(8)'))
ACOES = {'incluiu': 'incluiu', 'mudou': 'alterou', 'tirou': 'tirou da lista', 'semente': 'lista inicial'}


def garantir(cur):
    """Cria as tabelas e, na primeira vez (tabela e histórico vazios), grava a semente. Tabela de antes da regra do
    vencimento: cria as colunas e põe nos clientes da semente o prazo combinado (30 dias úteis)."""
    cur.execute(DDL)
    cur.execute(DDL_REMENDO)                       # 22/12/2026: o remendo (CT-e importados) e o status
    cur.execute("SELECT column_name FROM information_schema.columns WHERE table_name = 'antecip_clientes' "
                "AND column_name = 'prazo'")
    sem_regra = cur.fetchone() is None
    for tab, col, tipo in _COLS_REGRA:
        cur.execute(f'ALTER TABLE {tab} ADD COLUMN IF NOT EXISTS {col} {tipo}')
    if sem_regra:
        for raiz, (n, t) in PRAZO_SEMENTE.items():
            cur.execute("UPDATE antecip_clientes SET prazo = %s, prazo_tipo = %s WHERE raiz = %s AND prazo IS NULL",
                        (n, t, raiz))
    cur.execute("SELECT (SELECT count(*) FROM antecip_clientes), (SELECT count(*) FROM antecip_clientes_hist)")
    n, h = cur.fetchone()
    if not n and not h:
        for raiz, (nome, desde) in SEMENTE.items():
            pz, pt = PRAZO_SEMENTE.get(raiz, (None, 'fatura'))
            cur.execute("INSERT INTO antecip_clientes (raiz, nome, desde, prazo, prazo_tipo, por) "
                        "VALUES (%s, %s, %s, %s, %s, 'implantação')", (raiz, nome, desde, pz, pt))
            cur.execute("INSERT INTO antecip_clientes_hist (raiz, nome, acao, desde, prazo, prazo_tipo, por) "
                        "VALUES (%s, %s, 'semente', %s, %s, %s, 'implantação')", (raiz, nome, desde, pz, pt))


def ler_clientes(cur):
    """{raiz: {'nome', 'desde' (ISO), 'prazo', 'prazo_tipo', 'regra' (texto), 'por', 'em'}} — só os ativos."""
    cur.execute("""SELECT raiz, nome, desde, prazo, prazo_tipo, por,
                          to_char(em AT TIME ZONE 'America/Sao_Paulo', 'DD/MM/YYYY HH24:MI')
                     FROM antecip_clientes WHERE ativo ORDER BY nome""")
    out = {}
    for r, n, d, pz, pt, p, e in cur.fetchall():
        c = {'nome': n, 'desde': d.isoformat(), 'prazo': pz, 'prazo_tipo': (pt or 'fatura') if pz else 'fatura',
             'por': p, 'em': e}
        c['regra'] = regra_texto(c)
        out[r] = c
    return out


def historico(cur, limite=60):
    cur.execute("""SELECT raiz, nome, acao, desde, prazo, prazo_tipo, por,
                          to_char(em AT TIME ZONE 'America/Sao_Paulo', 'DD/MM/YYYY HH24:MI')
                     FROM antecip_clientes_hist ORDER BY em DESC, id DESC LIMIT %s""", (limite,))
    return [{'raiz': r, 'nome': n, 'acao': ACOES.get(a, a), 'desde': d.isoformat() if d else None,
             'regra': regra_texto({'prazo': pz, 'prazo_tipo': pt}) if a != 'tirou' else None, 'por': p, 'em': e}
            for r, n, a, d, pz, pt, p, e in cur.fetchall()]


def _raiz_valida(raiz):
    r = so_digitos(raiz)
    if len(r) != 8:
        raise ValueError('Escolha o cliente na lista de tomadores (a raiz do CNPJ tem 8 dígitos).')
    return r


def _regra_valida(prazo, prazo_tipo):
    """→ (prazo, tipo); 'fatura' = (None, 'fatura')."""
    t = prazo_tipo or PRAZO_PADRAO[1]
    if t not in PRAZO_TIPOS:
        raise ValueError('Escolha a regra do vencimento.')
    if t == 'fatura':
        return None, 'fatura'
    try:
        n = int(str(prazo).strip())
    except (TypeError, ValueError):
        raise ValueError('Informe o prazo do vencimento em dias.')
    if not 1 <= n <= 365:
        raise ValueError('O prazo do vencimento vai de 1 a 365 dias.')
    return n, t


def salvar_cliente(cur, raiz, nome, desde, por, prazo=PRAZO_PADRAO[0], prazo_tipo=PRAZO_PADRAO[1]):
    """Inclui o cliente na lista (ou volta com ele) ou muda a data de início / a regra do vencimento.
    → 'incluiu' | 'mudou' | 'igual'."""
    raiz = _raiz_valida(raiz)
    nome = _txt(nome)[:120]
    if not nome:
        raise ValueError('Falta o nome do cliente.')
    try:
        d = date.fromisoformat(str(desde or '')[:10])
    except ValueError:
        raise ValueError('Escolha a data de início.')
    if not date(2020, 1, 1) <= d <= date.today() + timedelta(days=366):
        raise ValueError('Data de início fora do razoável.')
    pz, pt = _regra_valida(prazo, prazo_tipo)
    cur.execute("SELECT ativo, desde, nome, prazo, COALESCE(prazo_tipo, 'fatura') FROM antecip_clientes "
                "WHERE raiz = %s FOR UPDATE", (raiz,))
    atual = cur.fetchone()
    if atual and atual[0] and atual[1] == d and atual[2] == nome and atual[3] == pz and (atual[4] if atual[3] else 'fatura') == pt:
        return 'igual'
    acao = 'mudou' if atual and atual[0] else 'incluiu'
    cur.execute("""INSERT INTO antecip_clientes (raiz, nome, desde, prazo, prazo_tipo, ativo, por, em)
                   VALUES (%s, %s, %s, %s, %s, TRUE, %s, NOW())
                   ON CONFLICT (raiz) DO UPDATE SET nome = EXCLUDED.nome, desde = EXCLUDED.desde, prazo = EXCLUDED.prazo,
                                                    prazo_tipo = EXCLUDED.prazo_tipo, ativo = TRUE,
                                                    por = EXCLUDED.por, em = NOW()""", (raiz, nome, d, pz, pt, por))
    cur.execute("INSERT INTO antecip_clientes_hist (raiz, nome, acao, desde, prazo, prazo_tipo, por) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s)", (raiz, nome, acao, d, pz, pt, por))
    return acao


def tirar_cliente(cur, raiz, por):
    raiz = _raiz_valida(raiz)
    cur.execute("UPDATE antecip_clientes SET ativo = FALSE, por = %s, em = NOW() WHERE raiz = %s AND ativo "
                "RETURNING nome, desde", (por, raiz))
    r = cur.fetchone()
    if not r:
        raise ValueError('Esse cliente não está na lista.')
    cur.execute("INSERT INTO antecip_clientes_hist (raiz, nome, acao, desde, por) VALUES (%s, %s, 'tirou', %s, %s)",
                (raiz, r[0], r[1], por))


# ── o remendo: CT-e importados de uma planilha (22/12/2026) ──────────────────────────────────────────────
# Pedido do usuário: no começo da antecipação já tinha uma planilha montada à mão, com CT-e emitidos antes da data
# de início e vencimentos digitados. "Todos esses precisam estar no painel, e o que tiver data vai a data que está
# ali, não a da regra — é só agora de início, depois segue normal." O admin sobe a planilha (o mesmo layout de 11
# colunas); cada linha é achada no 455 pelo CNPJ (raiz) + nº do CT-e e guardada pelo CTRC — subir de novo não
# duplica. Sem data na planilha: a regra do cliente. Os números ficam no banco (o repositório é público).
#
# O status (22/12/2026): Pendente (vermelho) / Enviado (verde), por CT-e, só para o controle de quem manda — não
# sai na planilha. Guarda quem marcou e quando.
DDL_REMENDO = """
CREATE TABLE IF NOT EXISTS antecip_avulsos (
    ctrc       VARCHAR(20) PRIMARY KEY,
    raiz       VARCHAR(8) NOT NULL,
    cte        INTEGER,
    vencimento DATE,
    arquivo    VARCHAR(160),
    por        VARCHAR(80),
    em         TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS antecip_status (
    ctrc       VARCHAR(20) PRIMARY KEY,
    enviado    BOOLEAN NOT NULL,
    por        VARCHAR(80),
    em         TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
"""
_RE_CTRC = re.compile(r'^[A-Z0-9]{2,4}\d{6}-\d$')
MAX_IMPORTAR = 3000


def ler_avulsos(cur):
    """{ctrc: vencimento ISO ou None} — os CT-e importados da planilha."""
    cur.execute("SELECT ctrc, vencimento FROM antecip_avulsos")
    return {c: (v.isoformat() if v else None) for c, v in cur.fetchall()}


def ler_status(cur):
    """{ctrc: {'enviado', 'por', 'em'}} — só quem já foi marcado; sem linha = pendente."""
    cur.execute("""SELECT ctrc, enviado, por, to_char(em AT TIME ZONE 'America/Sao_Paulo', 'DD/MM/YYYY HH24:MI')
                     FROM antecip_status""")
    return {c: {'enviado': bool(e), 'por': p, 'em': w} for c, e, p, w in cur.fetchall()}


def marcar_status(cur, ctrcs, enviado, por):
    """Marca os CT-e como enviados (True) ou pendentes (False). → quantos mudaram."""
    if not isinstance(ctrcs, list) or not ctrcs or len(ctrcs) > 5000:
        raise ValueError('Nenhum CT-e para marcar.')
    lista = sorted({_ctrc(c) for c in ctrcs})
    if any(not _RE_CTRC.match(c) for c in lista):
        raise ValueError('CTRC inválido.')
    if not isinstance(enviado, bool):
        raise ValueError('Status inválido.')
    n = 0
    for c in lista:
        cur.execute("""INSERT INTO antecip_status (ctrc, enviado, por, em) VALUES (%s, %s, %s, NOW())
                       ON CONFLICT (ctrc) DO UPDATE SET enviado = EXCLUDED.enviado, por = EXCLUDED.por, em = NOW()
                       WHERE antecip_status.enviado IS DISTINCT FROM EXCLUDED.enviado""", (c, enviado, por))
        n += cur.rowcount
    return n


def _sem_acento(s):
    import unicodedata
    return ''.join(ch for ch in unicodedata.normalize('NFD', str(s or '')) if unicodedata.category(ch) != 'Mn').upper()


def _data_planilha(v):
    """A data da coluna DATA VENCIMENTO: data do Excel ou texto (dd/mm/aaaa, aaaa-mm-dd). Vazio → None."""
    if v is None or str(v).strip() == '':
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    s = str(v).strip()
    for fmt in ('%d/%m/%Y', '%d/%m/%y', '%Y-%m-%d', '%d-%m-%Y', '%m-%d-%y'):
        try:
            return datetime.strptime(s[:10], fmt).date()
        except ValueError:
            pass
    raise ValueError(f'data "{s}" não reconhecida')


def ler_planilha(conteudo):
    """O .xlsx no layout da antecipação → [{'linha', 'cnpj', 'raiz', 'cte', 'venc' (date|None), 'valor'}], erros.
    Acha as colunas pelo cabeçalho (CNPJ, NºDOCUMENTO, DATA VENCIMENTO, VALOR), em qualquer aba que as tenha."""
    from openpyxl import load_workbook
    try:
        wb = load_workbook(io.BytesIO(conteudo), read_only=True, data_only=True)
    except Exception:
        raise ValueError('Não consegui abrir o arquivo — mande o .xlsx da planilha da antecipação.')
    for ws in wb.worksheets:
        linhas = ws.iter_rows(values_only=True)
        cab = next(linhas, None) or ()
        nomes = [re.sub(r'[^A-Z]', '', _sem_acento(c)) for c in cab]
        col = {}
        for i, n in enumerate(nomes):
            if n == 'CNPJ':
                col['cnpj'] = i
            elif 'DOCUMENTO' in n:
                col['cte'] = i
            elif 'VENCIMENTO' in n:
                col['venc'] = i
            elif n == 'VALOR':
                col['valor'] = i
        if {'cnpj', 'cte'} <= set(col):
            break
    else:
        raise ValueError('A planilha precisa das colunas CNPJ e NºDOCUMENTO (o layout da antecipação).')
    out, erros = [], []
    for k, r in enumerate(linhas, start=2):
        pega = lambda c: r[col[c]] if c in col and col[c] < len(r) else None
        if not any(v not in (None, '') for v in r):
            continue
        cn, doc = so_digitos(pega('cnpj')), so_digitos(str(pega('cte') or '').split('.')[0])
        if len(cn) < 12 or not doc:
            erros.append({'linha': k, 'motivo': 'sem CNPJ ou sem nº do CT-e'})
            continue
        try:
            venc = _data_planilha(pega('venc'))
        except ValueError as e:
            erros.append({'linha': k, 'cte': int(doc), 'motivo': str(e)})
            continue
        out.append({'linha': k, 'cnpj': cn.zfill(14), 'raiz': cn.zfill(14)[:8], 'cte': int(doc), 'venc': venc,
                    'valor': _num(pega('valor')) if pega('valor') not in (None, '') else None})
        if len(out) > MAX_IMPORTAR:
            raise ValueError(f'Planilha grande demais (máximo {MAX_IMPORTAR} linhas).')
    return out, erros


def casar(plan, achados, grupos=None):
    """Cada linha da planilha → o CT-e do 455 (mesmo cliente na régua do Faturamento e mesmo nº). Mais de um
    (séries diferentes): desempata pelo CNPJ da filial e pelo valor. → (casados, problemas)."""
    por_num = {}
    for c in achados:
        n = numero_cte(c.get('chave'), c.get('cte'))
        if n:
            por_num.setdefault(n, []).append(c)
    casados, prob = [], []
    for p in plan:
        cs = [c for c in por_num.get(p['cte'], [])
              if cliente_da_raiz(so_digitos(c.get('cnpj')).zfill(14)[:8], grupos) == cliente_da_raiz(p['raiz'], grupos)]
        if len(cs) > 1:
            cs = [c for c in cs if so_digitos(c.get('cnpj')).zfill(14) == p['cnpj']] or cs
        if len(cs) > 1 and p['valor'] is not None:
            cs = [c for c in cs if abs(_num(c.get('valor')) - p['valor']) < 0.01] or cs
        if not cs:
            prob.append({'linha': p['linha'], 'cte': p['cte'], 'motivo': 'não achei esse CT-e no SSW para esse CNPJ'})
        elif len(cs) > 1:
            prob.append({'linha': p['linha'], 'cte': p['cte'],
                         'motivo': 'mais de um CT-e com esse nº: ' + ', '.join(sorted(_ctrc(c.get('ctrc')) for c in cs))})
        else:
            c = cs[0]
            casados.append({**p, 'ctrc': _ctrc(c.get('ctrc')), 'emissao': _dia(c.get('emissao')),
                            'raiz_cli': cliente_da_raiz(p['raiz'], grupos)})
    return casados, prob


def importar(cur, casados, clientes, por, arquivo):
    """Grava os CT-e casados em `antecip_avulsos` sem duplicar (a chave é o CTRC). → contagem por resultado:
    'incluiu' · 'atualizou' (vencimento mudou) · 'ja_tinha' (já importado igual) · 'ja_no_painel' (o painel já
    traz e o vencimento já é o mesmo) · 'fora_lista' (cliente não está na lista da antecipação)."""
    cur.execute("SELECT ctrc, vencimento FROM antecip_avulsos")
    atuais = dict(cur.fetchall())
    cont = {'incluiu': 0, 'atualizou': 0, 'ja_tinha': 0, 'ja_no_painel': 0, 'fora_lista': 0}
    fora, feitos = [], set()
    for c in casados:
        if c['ctrc'] in feitos:                 # a mesma linha duas vezes na planilha
            cont['ja_tinha'] += 1
            continue
        feitos.add(c['ctrc'])
        cli = clientes.get(c['raiz_cli'])
        if not cli:
            cont['fora_lista'] += 1
            fora.append(c['cte'])
            continue
        venc = c['venc']
        if c['ctrc'] in atuais:
            if venc is None or atuais[c['ctrc']] == venc:
                cont['ja_tinha'] += 1           # sem data na planilha não apaga a data que já estava
                continue
            cur.execute("UPDATE antecip_avulsos SET vencimento = %s, arquivo = %s, por = %s, em = NOW() WHERE ctrc = %s",
                        (venc, arquivo, por, c['ctrc']))
            cont['atualizou'] += 1
            continue
        no_painel = (c['emissao'] or '') >= (cli.get('desde') or '9')
        if no_painel and (venc is None or venc.isoformat() == vencimento_regra(c['emissao'], cli)):
            cont['ja_no_painel'] += 1
            continue
        cur.execute("INSERT INTO antecip_avulsos (ctrc, raiz, cte, vencimento, arquivo, por) VALUES (%s, %s, %s, %s, %s, %s)",
                    (c['ctrc'], c['raiz_cli'], c['cte'], venc, arquivo, por))
        cont['incluiu'] += 1
    return cont, fora


# ── os tomadores para a busca da aba Clientes ────────────────────────────────────────────────────────────
TOMADORES_DIAS = 400          # quem pagou frete no último ano e pouco


def dax_tomadores(desde):
    t = _T455
    return (f'EVALUATE SUMMARIZECOLUMNS({t}[cnpj_pagador], {t}[cliente_pagador], '
            f'FILTER(ALL({t}[data_emissao]), {t}[data_emissao] >= {_dax_data(desde)}), '
            f'"n", COUNTROWS({t}), "valor", SUM({t}[valor_frete]), "ult", MAX({t}[data_emissao]))')


def tomadores(linhas, grupos=None):
    """As linhas (cnpj, nome, n, valor, ult) do 455 → uma por cliente (raiz na régua do Faturamento): o nome mais
    usado, quantos CNPJs, CT-e, valor e o último CT-e. Pessoa física (CPF) fica de fora."""
    por = {}
    for x in linhas:
        d = so_digitos(x.get('cnpj_pagador'))
        if len(d) <= 11 or not d.strip('0'):
            continue
        d = d.zfill(14)
        raiz = cliente_da_raiz(d[:8], grupos)
        p = por.setdefault(raiz, {'raiz': raiz, 'nomes': {}, 'cnpjs': set(), 'n': 0, 'valor': 0.0, 'ult': ''})
        nome = _txt(x.get('cliente_pagador'))
        p['nomes'][nome] = p['nomes'].get(nome, 0) + int(x.get('n') or 0)
        p['cnpjs'].add(d)
        p['n'] += int(x.get('n') or 0)
        p['valor'] += _num(x.get('valor'))
        p['ult'] = max(p['ult'], _dia(x.get('ult')) or '')
    out = []
    for p in por.values():
        out.append({'raiz': p['raiz'], 'nome': max(p['nomes'].items(), key=lambda kv: kv[1])[0] if p['nomes'] else '',
                    'cnpjs': len(p['cnpjs']), 'n': p['n'], 'valor': round(p['valor'], 2), 'ult': p['ult'] or None})
    out.sort(key=lambda p: -p['valor'])
    return out
