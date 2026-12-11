# -*- coding: utf-8 -*-
"""
Conciliação bancária (aba `conciliacao`, 11/12/2026).

O financeiro anexa o extrato do banco (OFX) e a tela casa cada movimento do banco com o que está
lançado no SSW — o relatório 456 (conta corrente do SSW) e, para os lotes "DEBITO VIA RET BCO", as
liquidações do 477 que formam o lote. O que a regra casa sozinha fica conciliado; o que ela só
desconfia vira sugestão (um clique confirma); o resto a pessoa concilia à mão ou marca o motivo.

Por que o 456 e não o 477: o 456 é tudo o que o financeiro lançou naquela conta (pagamentos CPG,
recebimentos FAT/ACN, manuais MAN, transferências, as linhas BCO do retorno bancário). O 477 entra
só para abrir o lote: medido em 14/10/2026 (contabil_gerador.lotes_ret_bco), o "DEBITO VIA RET
BCO-LIQUIDACAO" do dia é a soma das liquidações do 477 naquela conta e data de extrato que não têm
linha CPG própria no 456 — fecha ao centavo.

Regras (nesta ordem; um movimento só casa uma vez):
  1. decisões gravadas pela tela (vincular, marcar) — sempre vencem;
  2. mesmo dia e mesmo valor, 1:1 — conciliado. Com vários do mesmo valor no dia, pareia pela prova
     (CNPJ, os 6 dígitos visíveis do CPF mascarado, nome);
  3. lote RET BCO: componentes do 477 contra os débitos do banco no dia — conciliado;
  4. soma no mesmo dia (até 4 de um lado contra 1 do outro, ou 2 × 2) — SUGESTÃO;
  5. mesmo valor em até 3 dias de diferença, com prova ou valor único — SUGESTÃO.
"Não é este" grava uma recusa, e a regra nunca mais propõe aquele par.

Sem Flask aqui em cima: `registrar()` no fim liga as rotas. A lógica (`ler_ofx`, `conciliar`) é
testável sem banco e sem BI (_teste_conciliacao.py).
"""
import hashlib
import itertools
import re
import threading
import time
import unicodedata
from datetime import date, datetime, timedelta

JANELA_DIAS = 3          # regra 5: mesmo valor em data próxima
JANELA_CANDIDATOS = 5    # conciliação manual: lançamentos do SSW oferecidos em volta da data
MAX_GRUPO = 4            # regra 4: até 4 linhas somando 1
MAX_RESTO_GRUPO = 25     # acima disso no mesmo dia, a busca por soma fica de fora (explode)

MOTIVOS_BANCO = {
    'lancar_ssw': 'Falta lançar no SSW',
    'nao_lanca': 'Não se lança no SSW',
    'outro': 'Outro',
}
MOTIVOS_SSW = {
    'conferido': 'Conferido — não sai no banco',
    'estornar': 'Lançado errado — estornar no SSW',
    'outro': 'Outro',
}


# ── utilidades ───────────────────────────────────────────────────────────────

def _dig(v):
    return ''.join(c for c in str(v or '') if c.isdigit())


def _sem_zero(v):
    d = _dig(v).lstrip('0')
    return d or ('0' if _dig(v) else '')


def chave_conta(banco, agencia, conta):
    """Como o 456 grava: sem zero à esquerda e sem dígito."""
    return f'{_sem_zero(banco)}/{_sem_zero(agencia)}/{_sem_zero(conta)}'


def _r2(v):
    return round(float(v or 0), 2)


def _data(v):
    if v is None or v == '':
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    return datetime.fromisoformat(str(v)[:10]).date()


def _norm_nome(t):
    t = unicodedata.normalize('NFKD', str(t or '')).encode('ascii', 'ignore').decode().upper()
    t = re.sub(r'[^A-Z ]', ' ', t)
    return ' '.join(t.split())


_RUIDO_NOME = ('LTDA', 'ME', 'EIRELI', 'SA', 'S A', 'DE', 'DA', 'DO', 'DOS', 'DAS', 'E', 'EPP', 'MEI')


def _tokens(t):
    return [x for x in _norm_nome(t).split() if x not in _RUIDO_NOME and len(x) > 1]


def brl(v):
    s = f'{abs(v):,.2f}'.replace(',', '#').replace('.', ',').replace('#', '.')
    return ('-' if v < 0 else '') + s


# ── OFX ──────────────────────────────────────────────────────────────────────

_RE_CNPJ = re.compile(r'\d{2}\.?\d{3}\.?\d{3}[\s/]?\d{4}-?\d{2}')
_RE_CPF_MASC = re.compile(r'\*{3}\.?(\d{3})\.?(\d{3})-?\*{2}')
_RE_CPF = re.compile(r'(?<!\d)\d{3}\.\d{3}\.\d{3}-\d{2}(?!\d)')
_RE_PREFIXO = re.compile(r'^(PIX (ENVIADO|RECEBIDO)|TRANSFER[EÊ]NCIA PIX|PAGAMENTO PIX|RECEBIMENTO PIX|'
                         r'ESTORNO PIX|FAV\.?:)\s*', re.IGNORECASE)


def _tag(bloco, nome):
    m = re.search(rf'<{nome}>([^<\r\n]*)', bloco, re.IGNORECASE)
    return m.group(1).strip() if m else ''


def _decodificar(bruto):
    cab = bruto[:400].decode('ascii', 'ignore').upper()
    ordem = ('utf-8', 'cp1252') if 'UTF-8' in cab or 'ENCODING="UTF-8"' in cab else ('cp1252', 'utf-8')
    for enc in ordem:
        try:
            return bruto.decode(enc)
        except UnicodeDecodeError:
            continue
    return bruto.decode('latin-1')


def _dt8(s):
    """'20261211120000[-3:BRT]' -> date; vazio ou '00000000' (o Bradesco manda assim) -> None."""
    s = (s or '')[:8]
    try:
        return datetime.strptime(s, '%Y%m%d').date() if s.isdigit() and int(s) else None
    except ValueError:
        return None


def _valor_ofx(t):
    t = (t or '').strip().replace(' ', '')
    if ',' in t and '.' not in t:
        t = t.replace(',', '.')
    elif ',' in t and '.' in t:          # 1.234,56
        t = t.replace('.', '').replace(',', '.')
    return _r2(t)


# Bradesco (11/12/2026): o OFX não tem <NAME>; quem paga/recebe vem dentro do MEMO
# ("TED-TRANSF ELET DISPON REMET.QUIMICA AMPARO LTDA", "PIX RECEBIDO REM: REPOM S.A   10/12",
#  "TED D CC HBANK* DEST. RIZZA TRANSPORTES LT", "TRANSF CC PARA CC FULANO DE TAL").
_RE_NOME_NO_MEMO = re.compile(r'(?:REMET\.?/?|REM:|DEST\.|FAV\.?:|PARA C[CP](?: PJ| PF)?)\s*(.+)', re.IGNORECASE)


def nome_do_memo(memo):
    m = _RE_NOME_NO_MEMO.search(memo or '')
    if not m:
        return ''
    return re.sub(r'\s+\d{2}/\d{2}\s*$', '', m.group(1)).strip()


def contraparte(nome_ofx, memo=''):
    """Quem está do outro lado: o nome sai do NAME; CNPJ/CPF são procurados no NAME e no MEMO
    (o MEMO é o histórico do banco — "PIX EMITIDO OUTRA IF" — e não entra no nome)."""
    junto = ' '.join(t for t in (nome_ofx, memo) if t)
    cnpj = _RE_CNPJ.search(junto)
    cpf_m = _RE_CPF_MASC.search(junto)
    cpf = _RE_CPF.search(junto)
    nome = nome_ofx or nome_do_memo(memo)
    for rx in (_RE_CNPJ, _RE_CPF_MASC, _RE_CPF):
        nome = rx.sub(' ', nome)
    nome = _RE_PREFIXO.sub('', nome.strip())
    nome = re.sub(r'\s+\d{11}\b', ' ', nome)          # MEI: "Fulano 44805183802"
    nome = ' '.join(nome.split())
    return {
        'nome': nome,
        'cnpj8': _dig(cnpj.group(0))[:8] if cnpj else '',
        'cpf6': (cpf_m.group(1) + cpf_m.group(2)) if cpf_m else (_dig(cpf.group(0))[3:9] if cpf else ''),
    }


def ler_ofx(bruto):
    """bytes do .ofx -> dict com a conta, o período, o saldo e os movimentos. Levanta ValueError."""
    texto = _decodificar(bruto)
    if '<OFX>' not in texto.upper():
        raise ValueError('não é um arquivo OFX (falta a marca <OFX>)')
    conta = {
        'banco': _tag(texto, 'BANKID'),
        'agencia': _tag(texto, 'BRANCHID'),
        'conta': _tag(texto, 'ACCTID'),
    }
    if not conta['banco'] or not conta['conta']:
        raise ValueError('o OFX não diz banco e conta (BANKID/ACCTID)')
    movs = []
    for i, bloco in enumerate(re.findall(r'<STMTTRN>(.*?)</STMTTRN>', texto, re.IGNORECASE | re.DOTALL)):
        fitid = _tag(bloco, 'FITID')
        dt = _dt8(_tag(bloco, 'DTPOSTED'))
        if not dt:
            continue
        memo, nome = _tag(bloco, 'MEMO'), _tag(bloco, 'NAME')
        movs.append({
            'fitid': fitid or f'SEM-{dt:%Y%m%d}-{i}',
            'data': dt,
            'valor': _valor_ofx(_tag(bloco, 'TRNAMT')),
            'tipo': _tag(bloco, 'TRNTYPE'),
            'memo': memo, 'nome': nome,
            'documento': _tag(bloco, 'CHECKNUM') or _tag(bloco, 'REFNUM'),
            'ordem': i + 1,
        })
    if not movs:
        raise ValueError('o OFX não tem movimento (<STMTTRN>)')
    fitids = [m['fitid'] for m in movs]
    if len(set(fitids)) != len(fitids):
        raise ValueError('o OFX repete o mesmo FITID em dois movimentos — não dá para guardar sem duplicar')
    # o período cobre o cabeçalho E os movimentos: o Bradesco diz DTSTART = DTEND = 11/12 e manda 09 a 11/12
    datas = [m['data'] for m in movs]
    ini = min([d for d in (_dt8(_tag(texto, 'DTSTART')),) if d] + datas)
    fim = max([d for d in (_dt8(_tag(texto, 'DTEND')),) if d] + datas)
    bal = re.search(r'<LEDGERBAL>(.*?)</LEDGERBAL>', texto, re.IGNORECASE | re.DOTALL)
    return {
        **conta,
        'ini': ini, 'fim': fim,
        'saldo_final': _valor_ofx(_tag(bal.group(1), 'BALAMT')) if bal else None,
        'saldo_data': _dt8(_tag(bal.group(1), 'DTASOF')) if bal else None,
        'movimentos': movs,
        'sha256': hashlib.sha256(bruto).hexdigest(),
    }


def resolver_conta(ofx, contas):
    """Qual conta do 456 é este OFX. `contas` = [{'banco','agencia','conta','apelido'}] do 456.

    O ACCTID vem de jeitos diferentes por banco ('123456-7', '0000123456', '1234567'): tenta com e
    sem o último dígito (DV). Devolve (chave, []) ou (None, candidatas)."""
    b = _sem_zero(ofx['banco'])
    ag = _sem_zero(ofx['agencia'].split('-')[0]) if ofx.get('agencia') else ''
    bruta = ofx['conta']
    formas = {_sem_zero(bruta.split('-')[0])}
    d = _dig(bruta)
    if len(d) > 1:
        formas.add(_sem_zero(d[:-1]))
    formas.add(_sem_zero(d))
    do_banco = [c for c in contas if _sem_zero(c['banco']) == b]
    achou = [c for c in do_banco if _sem_zero(c['conta']) in formas]
    if len(achou) > 1 and ag:
        achou = [c for c in achou if _sem_zero(c['agencia']) == ag] or achou
    if len(achou) == 1:
        c = achou[0]
        return chave_conta(c['banco'], c['agencia'], c['conta']), []
    return None, (achou or do_banco)


# ── o motor ──────────────────────────────────────────────────────────────────

def _eh_lote(s):
    h = (s.get('historico') or '').upper()
    return h.startswith('DEBITO') and 'VIA RET BCO' in h


def chave_ssw(linhas):
    """Chave estável de cada linha do 456: o NLANCA (único por conta, conferido em 11/12/2026: 35.463
    de 35.463). As linhas BCO não têm NLANCA: data + valor + histórico + repetição."""
    vistos = {}
    for s in linhas:
        nl = _sem_zero(s.get('nlanca'))
        if nl:
            s['id'] = f'N{nl}'
            continue
        base = f"B{_data(s['data']).isoformat()}|{_r2(s['valor']):.2f}|{(s.get('historico') or '')[:40].strip()}"
        vistos[base] = vistos.get(base, 0) + 1
        s['id'] = f'{base}|{vistos[base]}'
    return linhas


def chave_nome(nome):
    """As duas primeiras palavras que identificam (sem DE/DA/LTDA…): 'Maria de Souza Olive' -> 'MARIA SOUZA'."""
    return ' '.join(_tokens(nome)[:2])


def _prova(b, s):
    """Segundo sinal além do valor. Devolve (peso, rótulo)."""
    docs = ' '.join(_dig(s.get(k)) for k in ('cnpj', 'cnpj_favorecido', 'cnpj_fornecedor') if s.get(k))
    cp = b['cp']
    if cp['cnpj8'] and docs and cp['cnpj8'] in docs:
        return 3, 'CNPJ'
    if cp['cpf6'] and docs:
        for d in docs.split():
            dd = d.lstrip('0').zfill(11) if len(d.lstrip('0')) <= 11 else d
            if len(dd) == 11 and dd[3:9] == cp['cpf6']:
                return 3, 'CPF'
    tb = _tokens(cp['nome'])
    alvo = ' '.join(_tokens(' '.join(str(s.get(k) or '') for k in
                                    ('nome', 'cliente_fornecedor', 'nome_favorecido', 'historico'))))
    if len(tb) >= 2 and tb[0] in alvo.split() and tb[1] in alvo.split():
        return 2, 'nome'
    # par aprendido numa conciliação anterior: o PIX vai para alguém diferente do fornecedor do SSW
    # (ex.: o PIX do saldo vai para a conta de um parente do motorista)
    for f in b.get('aprendidos') or ():
        ft = f.split()
        if ft and all(x in alvo.split() for x in ft):
            return 2, 'nome (par já conciliado)'
    if s.get('transferencia_interna') and ('MESMA TIT' in (b.get('memo') or '').upper()
                                          or 'RIZZA' in _norm_nome(cp['nome'])):
        return 2, 'transferência própria'
    return 0, ''


def _parear(bs, ss, recusas):
    """1:1 entre listas de MESMO valor: maior prova primeiro. Devolve [(b, s, rótulo)]."""
    pares = []
    for b in bs:
        for s in ss:
            if (b['id'], s['id']) in recusas:
                continue
            peso, rot = _prova(b, s)
            pares.append((-peso, b['ordem'], s.get('ordem') or 0, b, s, rot))
    pares.sort(key=lambda x: x[:3])
    usados_b, usados_s, saida = set(), set(), []
    for _, _, _, b, s, rot in pares:
        if b['id'] in usados_b or s['id'] in usados_s:
            continue
        usados_b.add(b['id']); usados_s.add(s['id'])
        saida.append((b, s, rot))
    return saida


def _somas(itens, k):
    for combo in itertools.combinations(itens, k):
        yield _r2(sum(x['valor'] for x in combo)), combo


def conciliar(banco, ssw, componentes, decisoes, cobertura_456=None, dias_banco=None, pendentes=None,
              outras=None, aprendidos=None):
    """
    banco       [{'id','data','valor','memo','nome','documento','ordem'}] — o extrato importado
    ssw         [{'id','data','valor','orig','nlanca','cliente_fornecedor','historico','cnpj',
                  'transferencia_interna','ordem', ...}] — o 456 (só realizado) em volta do período
    componentes {(data): [{'id','valor','nome','cnpj_favorecido',...}]} — liquidações do 477 sem
                linha CPG no 456 (o que forma o lote RET BCO), por data de extrato
    decisoes    [{'id','acao','banco':[ids],'ssw':[ids],'motivo','obs','quem','quando'}] ativas
    cobertura_456  último dia que o 456 já trouxe (depois disso o banco "aguarda" o SSW)
    dias_banco  dias com extrato importado (só neles uma linha do SSW sem banco é "sobra")
    pendentes   despesas PENDENTES do 477 em volta do período ({'id': 'P<uni>-<nl>-<parc>', 'valor' < 0,
                'data' = data de pagamento, ...}). Débito do banco que casa com uma delas fica "baixar" — pago no
                banco e ainda não baixado no SSW: é a fila do robô da 476.
    outras      liquidações do 477 baixadas em OUTRA conta do SSW ({'id': 'O…', 'valor' < 0, 'data' = data do
                extrato, 'conta_label', …}). Débito daqui que só casa com uma delas = "outra": o dinheiro saiu
                desta conta e a baixa foi lançada na outra (medido 10/12/2026: 4 adiantamentos do Sicoob baixados
                no Bradesco/BB).
    aprendidos  {chave do nome no banco: {chave do fornecedor no SSW}} das conciliações gravadas (vale como prova).

    Devolve {'banco': [...linhas com 'status'], 'ssw': {id: linha com 'usado_por'}, 'sobras': [...]}.
    """
    B = {b['id']: dict(b, cp=contraparte(b.get('nome'), b.get('memo'))) for b in banco}
    for b in B.values():
        b['aprendidos'] = (aprendidos or {}).get(chave_nome(b['cp']['nome']), set())
    O = {o['id']: dict(o) for o in (outras or [])}
    S = {s['id']: dict(s) for s in ssw}
    comp = {}
    for dia, lista in (componentes or {}).items():
        for c in lista:
            comp[c['id']] = dict(c, data=dia, componente=True)
    P = {p['id']: dict(p, pendente=True) for p in (pendentes or [])}
    # despesa que já foi baixada (saiu do PEND) aparece no 456 como CPG com a mesma chave do 477: um vínculo
    # gravado com a pendente passa sozinho para a linha baixada — vira "Conciliado" no dia seguinte
    cpg_por_chave = {}
    for s in S.values():
        if s.get('ref_477_numlancto'):
            k = f"P{str(s.get('ref_477_uni') or '').strip().upper()}-{_sem_zero(s['ref_477_numlancto'])}-" \
                f"{_sem_zero(s.get('ref_477_parcela'))}"
            cpg_por_chave[k] = s['id']
    res = {bid: {'status': None} for bid in B}
    usado_s = {}                      # id ssw -> grupo
    recusas = set()
    marcas_ssw = {}
    grupo_seq = itertools.count(1)

    def casar(bids, sids, status, prova, decisao=None):
        # com despesa pendente do 477 do lado do SSW, o que está "ok" é a ligação — a baixa ainda falta
        if status == 'ok' and any(x in P for x in sids):
            status = 'baixar'
        g = decisao['id'] if decisao else f'a{next(grupo_seq)}'
        for bid in bids:
            aviso = res[bid].get('aviso')
            res[bid] = {'status': status, 'prova': prova, 'grupo': g, 'ssw': list(sids),
                        'banco_grupo': list(bids), 'decisao': decisao}
            if aviso:
                res[bid]['aviso'] = aviso
        for sid in sids:
            usado_s[sid] = g

    # 1. decisões da tela
    for d in decisoes:
        if d['acao'] == 'recusar':
            for bid in d.get('banco') or []:
                for sid in d.get('ssw') or []:
                    recusas.add((bid, sid))
    for d in decisoes:
        bids = [x for x in (d.get('banco') or []) if x in B]
        if d['acao'] == 'vincular':
            sids = [x if x in P or x in S or x in comp or x not in cpg_por_chave else cpg_por_chave[x]
                    for x in (d.get('ssw') or [])]
            faltam = [x for x in sids if x not in S and x not in comp and x not in P]
            if faltam or not bids or any(res[b]['status'] for b in bids) or any(x in usado_s for x in sids):
                for b in bids:
                    if not res[b]['status']:
                        res[b]['aviso'] = ('o vínculo gravado aponta lançamento que não está mais no SSW'
                                           if faltam else 'vínculo gravado conflita com outro')
                continue
            casar(bids, sids, 'ok', 'manual', d)
        elif d['acao'] == 'marcar' and bids:
            for b in bids:
                if not res[b]['status']:
                    res[b] = {'status': 'marcado', 'motivo': d.get('motivo'), 'obs': d.get('obs'),
                              'decisao': d, 'ssw': []}
        elif d['acao'] == 'marcar' and d.get('ssw'):
            for sid in d['ssw']:
                if sid in S and sid not in usado_s:
                    marcas_ssw[sid] = d
                    usado_s[sid] = f'm{d["id"]}'

    def livres_b(dia=None):
        return [b for bid, b in B.items() if not res[bid]['status'] and (dia is None or b['data'] == dia)]

    dias = sorted({b['data'] for b in B.values()})

    # Lote que fecha com o 477 e não aparece inteiro no banco é ABERTO: os componentes entram no lugar
    # da linha do lote e disputam os débitos do banco junto com os CPG (quem decide o par é a prova).
    # Lote que aparece inteiro numa linha do banco fica como está e casa 1:1 na regra 2.
    abertos = set()
    for dia in dias:
        lotes = [s for s in S.values() if _eh_lote(s) and _data(s['data']) == dia and s['id'] not in usado_s]
        cs = [c for c in comp.values() if c['data'] == dia and c['id'] not in usado_s]
        if not lotes or not cs:
            continue
        total = _r2(sum(_r2(s['valor']) for s in lotes))
        fecha = abs(_r2(sum(_r2(c['valor']) for c in cs)) - total) < 0.01
        inteiro = any(b['valor'] == total and not res[b['id']]['status'] for b in B.values() if b['data'] == dia)
        if fecha and not inteiro:
            abertos.add(dia)

    def livres_s(dia):
        if dia in abertos:
            return [s for s in S.values() if s['id'] not in usado_s and _data(s['data']) == dia
                    and not _eh_lote(s)] + \
                   [c for c in comp.values() if c['data'] == dia and c['id'] not in usado_s]
        return [s for s in S.values() if s['id'] not in usado_s and _data(s['data']) == dia]

    # 2. mesmo dia, mesmo valor
    for dia in dias:
        por_v_b, por_v_s = {}, {}
        for b in livres_b(dia):
            por_v_b.setdefault(b['valor'], []).append(b)
        for s in livres_s(dia):
            por_v_s.setdefault(_r2(s['valor']), []).append(s)
        for v, bs in por_v_b.items():
            ss = por_v_s.get(v) or []
            for b, s, rot in _parear(bs, ss, recusas):
                prova = rot or ('valor único no dia' if len(bs) == 1 and len(ss) == 1 else 'valor (iguais no dia)')
                if s.get('componente'):
                    prova = 'lote RET BCO' + (f' · {rot}' if rot else '')
                casar([b['id']], [s['id']], 'ok', prova)

    # 3. lote que NÃO fecha com o 477: os componentes viram sugestão
    for dia in dias:
        if dia in abertos:
            continue
        lotes = [s for s in livres_s(dia) if _eh_lote(s)]
        cs = [c for c in comp.values() if c['data'] == dia and c['id'] not in usado_s]
        if not lotes or not cs:
            continue
        # os dois lados negativos: o lote é débito no 456 e o componente vem como débito
        fecha = abs(_r2(sum(_r2(c['valor']) for c in cs)) - _r2(sum(_r2(s['valor']) for s in lotes))) < 0.01
        por_v_c = {}
        for c in cs:
            por_v_c.setdefault(_r2(c['valor']), []).append(c)
        for v, bs in {v: [b for b in livres_b(dia) if b['valor'] == v] for v in por_v_c}.items():
            for b, c, rot in _parear(bs, por_v_c[v], recusas):
                casar([b['id']], [c['id']], 'ok' if fecha else 'sug',
                      'lote RET BCO' + (f' · {rot}' if rot else '') + ('' if fecha else ' (lote não fecha)'))
        if all(c['id'] in usado_s for c in cs) and fecha:
            for s in lotes:
                usado_s[s['id']] = 'lote'

    # 4. soma no mesmo dia — sugestão
    def ssw_do_dia(dia):
        itens = [s for s in livres_s(dia) if not _eh_lote(s)]
        if dia not in abertos:
            itens += [c for c in comp.values() if c['data'] == dia and c['id'] not in usado_s]
        return itens

    def mesmo_sinal(a, b):
        return (_r2(a['valor']) > 0) == (_r2(b['valor']) > 0)

    def achar_soma(alvo, itens):
        for k in range(2, MAX_GRUPO + 1):
            for soma, combo in _somas([x for x in itens if mesmo_sinal(x, alvo)], k):
                if abs(soma - _r2(alvo['valor'])) < 0.01:
                    return combo
        return None

    for dia in dias:
        if len(livres_b(dia)) > MAX_RESTO_GRUPO or len(ssw_do_dia(dia)) > MAX_RESTO_GRUPO:
            continue
        # várias linhas do banco = 1 lançamento do SSW
        for alvo in ssw_do_dia(dia):
            combo = achar_soma(alvo, livres_b(dia))
            if combo:
                casar([b['id'] for b in combo], [alvo['id']], 'sug', f'soma de {len(combo)} no banco')
        # 1 linha do banco = vários lançamentos do SSW
        for alvo in livres_b(dia):
            combo = achar_soma(alvo, ssw_do_dia(dia))
            if combo:
                casar([alvo['id']], [s['id'] for s in combo], 'sug', f'soma de {len(combo)} no SSW')
        # 2 × 2 (ex.: dois débitos de TD no banco = linha do retorno + tarifa no SSW)
        bs = livres_b(dia)
        ss = [s for s in livres_s(dia) if not _eh_lote(s)]
        if 2 <= len(bs) <= 12 and 2 <= len(ss) <= 12:
            somas_s = {}
            for soma, combo in _somas(ss, 2):
                somas_s.setdefault(soma, combo)
            for soma, combo_b in _somas(bs, 2):
                cs_ = somas_s.get(soma)
                if cs_ and all(not res[b['id']]['status'] for b in combo_b) \
                        and all(s['id'] not in usado_s for s in cs_):
                    casar([b['id'] for b in combo_b], [s['id'] for s in cs_], 'sug', '2 × 2 pela soma')

    # 5. mesmo valor em data próxima — sugestão
    for b in sorted(livres_b(), key=lambda x: x['ordem']):
        perto = [s for s in S.values() if s['id'] not in usado_s and _r2(s['valor']) == b['valor']
                 and 0 < abs((_data(s['data']) - b['data']).days) <= JANELA_DIAS
                 and (b['id'], s['id']) not in recusas]
        if not perto:
            continue
        com_prova = [(p, _prova(b, p)) for p in perto]
        com_prova.sort(key=lambda x: (-x[1][0], abs((_data(x[0]['data']) - b['data']).days)))
        s, (peso, rot) = com_prova[0]
        if peso or len(perto) == 1:
            dias_ = (_data(s['data']) - b['data']).days
            casar([b['id']], [s['id']], 'sug',
                  f'mesmo valor {abs(dias_)} dia(s) {"depois" if dias_ > 0 else "antes"}' + (f' · {rot}' if rot else ''))

    for dia in abertos:
        if all(c['id'] in usado_s for c in comp.values() if c['data'] == dia):
            for s in S.values():
                if _eh_lote(s) and _data(s['data']) == dia and s['id'] not in usado_s:
                    usado_s[s['id']] = 'lote'

    # 6. pago no banco e PENDENTE no 477 — a fila da 476
    def perto(b, p):
        return abs((_data(p['data']) - b['data']).days) <= JANELA_CANDIDATOS

    for b in sorted([x for x in livres_b() if x['valor'] < 0], key=lambda x: x['ordem']):
        cands = [p for p in P.values() if p['id'] not in usado_s and _r2(p['valor']) == b['valor']
                 and perto(b, p) and (b['id'], p['id']) not in recusas]
        if not cands:
            continue
        prov = sorted(((p, _prova(b, p)) for p in cands),
                      key=lambda x: (-x[1][0], abs((_data(x[0]['data']) - b['data']).days)))
        p, (peso, rot) = prov[0]
        if peso:
            casar([b['id']], [p['id']], 'baixar', f'pendente no 477 · {rot}')
        elif len(cands) == 1:
            casar([b['id']], [p['id']], 'sug', 'pendente no 477 · só o valor')
    # várias parcelas do MESMO fornecedor pagas numa saída só (ex.: duas contas da mesma empresa num boleto)
    for b in sorted([x for x in livres_b() if x['valor'] < 0], key=lambda x: x['ordem']):
        por_forn = {}
        for p in P.values():
            if p['id'] not in usado_s and perto(b, p) and _r2(p['valor']) < 0:
                k = _dig(p.get('cnpj_fornecedor')) or _norm_nome(p.get('cliente_fornecedor'))
                por_forn.setdefault(k, []).append(p)
        for k, ps in por_forn.items():
            if not k or len(ps) < 2 or len(ps) > MAX_RESTO_GRUPO:
                continue
            combo = achar_soma(b, ps)
            if combo:
                casar([b['id']], [p['id'] for p in combo], 'sug', f'soma de {len(combo)} pendentes do mesmo fornecedor')
                break

    # 7. baixado no SSW em OUTRA conta (o dinheiro saiu daqui) — só com prova de nome/documento
    for b in sorted([x for x in livres_b() if x['valor'] < 0], key=lambda x: x['ordem']):
        cands = [o for o in O.values() if o['id'] not in usado_s and _r2(o['valor']) == b['valor']
                 and abs((_data(o['data']) - b['data']).days) <= JANELA_DIAS and (b['id'], o['id']) not in recusas]
        if not cands:
            continue
        prov = sorted(((o, _prova(b, o)) for o in cands),
                      key=lambda x: (-x[1][0], abs((_data(x[0]['data']) - b['data']).days)))
        o, (peso, rot) = prov[0]
        # só com prova: valor igual em outra conta, sem nome/documento, é coincidência (visto em 10/12/2026)
        if peso:
            casar([b['id']], [o['id']], 'outra', f"baixado no SSW em {o.get('conta_label') or o.get('conta')} · {rot}")

    # o que sobrou do banco
    for bid, b in B.items():
        if not res[bid]['status']:
            aguarda = cobertura_456 and b['data'] > cobertura_456
            res[bid].update({'status': 'aguarda' if aguarda else 'falta', 'ssw': []})

    linhas = []
    for bid, b in sorted(B.items(), key=lambda x: (x[1]['data'], x[1]['ordem'])):
        r = res[bid]
        linhas.append({**{k: v for k, v in b.items() if k not in ('cp', 'aprendidos')}, 'contraparte': b['cp'], **r,
                       'decisao': _resumo_decisao(r.get('decisao'))})

    dias_b = set(dias_banco or dias)
    sobras = []
    for sid, s in S.items():
        if _data(s['data']) not in dias_b:
            continue
        if sid in marcas_ssw:
            sobras.append({**s, 'status': 'marcado', 'motivo': marcas_ssw[sid].get('motivo'),
                           'obs': marcas_ssw[sid].get('obs'), 'decisao': _resumo_decisao(marcas_ssw[sid])})
        elif sid not in usado_s:
            item = {**s, 'status': 'sobra'}
            if _eh_lote(s):
                cs = [c for c in comp.values() if c['data'] == _data(s['data'])]
                item['lote'] = {'componentes': len(cs), 'soma': _r2(sum(c['valor'] for c in cs)),
                                'casados': sum(1 for c in cs if c['id'] in usado_s)}
            sobras.append(item)
    for cid, c in comp.items():
        if c['data'] in dias_b and cid not in usado_s and any(
                _eh_lote(s) and _data(s['data']) == c['data'] and s['id'] not in usado_s for s in S.values()):
            sobras.append({**c, 'status': 'sobra', 'orig': 'LOTE'})
    sobras.sort(key=lambda x: (_data(x['data']), -abs(_r2(x['valor']))))
    for s in list(S.values()) + list(comp.values()):
        s['usado_por'] = usado_s.get(s['id'])
    for p in list(P.values()) + list(O.values()):
        p['usado_por'] = usado_s.get(p['id'])
    return {'banco': linhas, 'sobras': sobras, 'ssw': S, 'componentes': comp, 'pendentes': P, 'outras': O}


def _resumo_decisao(d):
    if not d:
        return None
    return {k: d.get(k) for k in ('id', 'acao', 'motivo', 'obs', 'quem', 'quando')}


def kpis(res):
    def soma(xs):
        return {'n': len(xs), 'v': _r2(sum(x['valor'] for x in xs))}
    L = res['banco']
    return {
        'banco': soma(L),
        'entradas': soma([x for x in L if x['valor'] > 0]),
        'saidas': soma([x for x in L if x['valor'] < 0]),
        'ok': soma([x for x in L if x['status'] == 'ok']),
        'sug': soma([x for x in L if x['status'] == 'sug']),
        'falta': soma([x for x in L if x['status'] == 'falta']),
        'marcado': soma([x for x in L if x['status'] == 'marcado']),
        'aguarda': soma([x for x in L if x['status'] == 'aguarda']),
        'baixar': soma([x for x in L if x['status'] == 'baixar']),
        'outra': soma([x for x in L if x['status'] == 'outra']),
        'sobra': soma([x for x in res['sobras'] if x['status'] == 'sobra']),
    }


# ── Postgres do app ──────────────────────────────────────────────────────────

_DDL = """
CREATE TABLE IF NOT EXISTS conc_arquivo (
    id SERIAL PRIMARY KEY,
    conta TEXT NOT NULL,
    ini DATE, fim DATE,
    saldo_final NUMERIC(16,2), saldo_data DATE,
    nome TEXT, sha256 TEXT UNIQUE,
    movimentos INT, novos INT,
    quem TEXT, quando TIMESTAMPTZ DEFAULT now()
);
CREATE TABLE IF NOT EXISTS conc_banco (
    conta TEXT NOT NULL,
    fitid TEXT NOT NULL,
    data DATE NOT NULL,
    valor NUMERIC(16,2) NOT NULL,
    tipo TEXT, memo TEXT, nome TEXT, documento TEXT,
    ordem INT,
    arquivo_id INT REFERENCES conc_arquivo(id),
    PRIMARY KEY (conta, fitid)
);
CREATE INDEX IF NOT EXISTS conc_banco_data ON conc_banco (conta, data);
CREATE TABLE IF NOT EXISTS conc_decisao (
    id SERIAL PRIMARY KEY,
    conta TEXT NOT NULL,
    acao TEXT NOT NULL,                -- vincular | recusar | marcar
    banco TEXT[] NOT NULL DEFAULT '{}',
    ssw TEXT[] NOT NULL DEFAULT '{}',
    motivo TEXT, obs TEXT,
    quem TEXT, quando TIMESTAMPTZ DEFAULT now(),
    ativo BOOLEAN NOT NULL DEFAULT TRUE,
    desfeito_por TEXT, desfeito_em TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS conc_decisao_conta ON conc_decisao (conta) WHERE ativo;
-- par "nome no banco -> fornecedor no SSW" aprendido numa conciliação; vale enquanto a decisão estiver ativa
CREATE TABLE IF NOT EXISTS conc_par_nome (
    decisao_id INT NOT NULL REFERENCES conc_decisao(id),
    banco_chave TEXT NOT NULL,
    forn_chave TEXT NOT NULL,
    PRIMARY KEY (decisao_id, banco_chave, forn_chave)
);
"""
_PRONTO = {'ok': False}


def _garantir(conn):
    if _PRONTO['ok']:
        return
    with conn.cursor() as cur:
        cur.execute(_DDL)
    conn.commit()
    _PRONTO['ok'] = True


def importar(get_db, ofx, conta, nome_arquivo, quem):
    """Grava o extrato. Reimportar o mesmo arquivo não faz nada; outro arquivo do mesmo dia só
    acrescenta o que é novo (chave = conta + FITID)."""
    conn = get_db()
    try:
        _garantir(conn)
        with conn.cursor() as cur:
            cur.execute('SELECT id, quando FROM conc_arquivo WHERE sha256 = %s', (ofx['sha256'],))
            ja = cur.fetchone()
            if ja:
                return {'repetido': True, 'novos': 0, 'movimentos': len(ofx['movimentos'])}
            cur.execute("""INSERT INTO conc_arquivo (conta, ini, fim, saldo_final, saldo_data, nome, sha256,
                                                     movimentos, quem) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
                           RETURNING id""",
                        (conta, ofx['ini'], ofx['fim'], ofx['saldo_final'], ofx['saldo_data'], nome_arquivo,
                         ofx['sha256'], len(ofx['movimentos']), quem))
            aid = cur.fetchone()[0]
            novos = 0
            for m in ofx['movimentos']:
                cur.execute("""INSERT INTO conc_banco (conta, fitid, data, valor, tipo, memo, nome, documento,
                                                       ordem, arquivo_id)
                               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (conta, fitid) DO NOTHING""",
                            (conta, m['fitid'], m['data'], m['valor'], m['tipo'], m['memo'], m['nome'],
                             m['documento'], m['ordem'], aid))
                novos += cur.rowcount
            cur.execute('UPDATE conc_arquivo SET novos = %s WHERE id = %s', (novos, aid))
        conn.commit()
        return {'repetido': False, 'novos': novos, 'movimentos': len(ofx['movimentos'])}
    finally:
        conn.close()


def ler_banco(get_db, conta, de, ate):
    conn = get_db()
    try:
        _garantir(conn)
        with conn.cursor() as cur:
            cur.execute("""SELECT fitid, data, valor, tipo, memo, nome, documento, ordem FROM conc_banco
                           WHERE conta = %s AND data BETWEEN %s AND %s ORDER BY data, ordem""", (conta, de, ate))
            banco = [{'id': r[0], 'fitid': r[0], 'data': r[1], 'valor': _r2(r[2]), 'tipo': r[3], 'memo': r[4],
                      'nome': r[5], 'documento': r[6], 'ordem': r[7]} for r in cur.fetchall()]
            cur.execute("""SELECT ini, fim, saldo_final, saldo_data, nome, quem, quando, movimentos, novos
                           FROM conc_arquivo WHERE conta = %s AND fim >= %s AND ini <= %s ORDER BY quando""",
                        (conta, de, ate))
            arqs = [dict(zip(('ini', 'fim', 'saldo_final', 'saldo_data', 'nome', 'quem', 'quando',
                              'movimentos', 'novos'), r)) for r in cur.fetchall()]
            cur.execute("""SELECT id, acao, banco, ssw, motivo, obs, quem, quando FROM conc_decisao
                           WHERE conta = %s AND ativo ORDER BY quando, id""", (conta,))
            decisoes = [dict(zip(('id', 'acao', 'banco', 'ssw', 'motivo', 'obs', 'quem', 'quando'), r))
                        for r in cur.fetchall()]
        return banco, arqs, decisoes
    finally:
        conn.close()


def pares_aprendidos(get_db):
    """{chave do nome no banco: {chave do fornecedor}} — só de decisões ativas (desfazer desaprende)."""
    conn = get_db()
    try:
        _garantir(conn)
        with conn.cursor() as cur:
            cur.execute("""SELECT p.banco_chave, p.forn_chave FROM conc_par_nome p
                           JOIN conc_decisao d ON d.id = p.decisao_id AND d.ativo""")
            saida = {}
            for bch, fch in cur.fetchall():
                saida.setdefault(bch, set()).add(fch)
            return saida
    finally:
        conn.close()


def contas_importadas(get_db):
    conn = get_db()
    try:
        _garantir(conn)
        with conn.cursor() as cur:
            cur.execute("""SELECT conta, MIN(data), MAX(data), COUNT(1) FROM conc_banco GROUP BY conta""")
            return {r[0]: {'de': r[1], 'ate': r[2], 'n': r[3]} for r in cur.fetchall()}
    finally:
        conn.close()


def gravar(get_db, b, quem):
    """Uma ação da tela. Devolve (None, id) ou (mensagem de erro, None)."""
    acao, conta = b.get('acao'), str(b.get('conta') or '').strip()
    bancos = [str(x) for x in (b.get('banco') or []) if str(x).strip()]
    ssws = [str(x) for x in (b.get('ssw') or []) if str(x).strip()]
    if not conta:
        return 'informe a conta', None
    conn = get_db()
    try:
        _garantir(conn)
        with conn.cursor() as cur:
            if acao == 'desfazer':
                cur.execute("""UPDATE conc_decisao SET ativo = FALSE, desfeito_por = %s, desfeito_em = now()
                               WHERE id = %s AND conta = %s AND ativo""", (quem, int(b.get('id') or 0), conta))
                if not cur.rowcount:
                    return 'decisão não encontrada (já desfeita?)', None
                conn.commit()
                return None, None
            if acao == 'vincular':
                if not bancos or not ssws:
                    return 'escolha a linha do banco e o(s) lançamento(s) do SSW', None
            elif acao == 'recusar':
                if not bancos or not ssws:
                    return 'informe o par recusado', None
            elif acao == 'marcar':
                motivos = MOTIVOS_BANCO if bancos else MOTIVOS_SSW
                if not (bancos or ssws):
                    return 'informe a linha', None
                if b.get('motivo') not in motivos:
                    return 'escolha o motivo', None
                if b.get('motivo') == 'outro' and not (b.get('obs') or '').strip():
                    return 'em "Outro", escreva o motivo na observação', None
            else:
                return 'ação desconhecida', None
            if acao in ('vincular', 'marcar'):
                # um movimento só tem uma decisão ativa: a nova substitui a anterior
                cur.execute("""UPDATE conc_decisao SET ativo = FALSE, desfeito_por = %s, desfeito_em = now()
                               WHERE conta = %s AND ativo AND acao IN ('vincular', 'marcar')
                                 AND (banco && %s::text[] OR ssw && %s::text[])""", (quem, conta, bancos, ssws))
            cur.execute("""INSERT INTO conc_decisao (conta, acao, banco, ssw, motivo, obs, quem)
                           VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
                        (conta, acao, bancos, ssws, b.get('motivo') or None, (b.get('obs') or '').strip() or None,
                         quem))
            novo = cur.fetchone()[0]
            # aprende o par só quando o nome do banco é DIFERENTE do fornecedor (o caso que precisa aprender)
            ap = b.get('aprender') or {}
            bch = chave_nome(ap.get('banco'))
            if acao == 'vincular' and len(bch.split()) == 2:
                for forn in ap.get('fornecedores') or []:
                    fch = chave_nome(forn)
                    if fch and fch != bch:
                        cur.execute("""INSERT INTO conc_par_nome (decisao_id, banco_chave, forn_chave)
                                       VALUES (%s,%s,%s) ON CONFLICT DO NOTHING""", (novo, bch, fch))
        conn.commit()
        return None, novo
    finally:
        conn.close()


# ── Power BI (456 no dataset contábil, 477 no DRE) ───────────────────────────

T456 = "'public extrato_bancario_456'"
T477 = "'public consulta_despesas_477'"
_COLS_456 = ['nlanca', 'orig', 'data', 'documento', 'cnpj', 'cliente_fornecedor', 'historico', 'valor',
             'sit', 'saldo', 'ordem', 'transferencia_interna', 'ref_477_uni', 'ref_477_numlancto',
             'ref_477_parcela']
_COLS_PEND = ['uni', 'numlancto', 'parcela', 'evento', 'nome_fornecedor', 'cnpj_fornecedor', 'nome_favorecido',
              'cnpj_favorecido', 'historico_despesa', 'vlr_final', 'data_pgto', 'vencimen', 'aprovacao']
_COLS_LIQ = ['uni', 'numlancto', 'parcela', 'evento', 'descr_evento', 'nome_fornecedor', 'cnpj_fornecedor',
             'nome_favorecido', 'cnpj_favorecido', 'historico_despesa', 'vlr_final', 'liq_valor',
             'liq_ban', 'liq_agen', 'liq_ctacorrent', 'liq_data_extrato', 'liq_formaliquid']


def _dax_data(d):
    return f'DATE({d.year},{d.month},{d.day})'


def _sel(tabela, cols):
    return ', '.join(f'"{c}", {tabela}[{c}]' for c in cols)


def _filtro_conta(conta):
    b, a, c = conta.split('/')
    return f'{T456}[banco] = "{b}" && {T456}[agencia] = "{a}" && {T456}[conta] = "{c}"'


def contas_456(dax456):
    rows = dax456(f'EVALUATE SUMMARIZECOLUMNS({T456}[banco], {T456}[agencia], {T456}[conta], '
                  f'{T456}[conta_apelido], "ate", MAX({T456}[periodo_fim]))')
    return [{'banco': r['banco'], 'agencia': r['agencia'], 'conta': r['conta'], 'apelido': r['conta_apelido'],
             'chave': chave_conta(r['banco'], r['agencia'], r['conta']), 'cobertura': str(r['ate'] or '')[:10]}
            for r in rows]


def dados_bi(dax456, dax477, conta, de, ate):
    """O 456 da conta em volta do período, a cobertura dele e os componentes dos lotes RET BCO."""
    ini, fim = de - timedelta(days=JANELA_CANDIDATOS), ate + timedelta(days=JANELA_CANDIDATOS)
    f = _filtro_conta(conta)
    ssw = dax456(f'EVALUATE SELECTCOLUMNS(FILTER({T456}, {f} && {T456}[realizado] = TRUE() && '
                 f'{T456}[data] >= {_dax_data(ini)} && {T456}[data] <= {_dax_data(fim)}), {_sel(T456, _COLS_456)})')
    cob = dax456(f'EVALUATE ROW("ate", CALCULATE(MAX({T456}[periodo_fim]), FILTER({T456}, {f})))')
    cobertura = _data((cob[0].get('ate') or cob[0].get('[ate]')) if cob else None)
    for s in ssw:
        s['data'] = _data(s['data'])
        s['valor'] = _r2(s['valor'])
    chave_ssw(ssw)

    # Liquidações do 477 em volta do período, de TODAS as contas — uma consulta só para duas coisas:
    #  · desta conta, sem linha CPG no 456: os componentes do lote "DEBITO VIA RET BCO";
    #  · de OUTRAS contas: a baixa lançada na conta errada (o dinheiro saiu daqui, a baixa foi para lá).
    liq = dax477(f'EVALUATE SELECTCOLUMNS(FILTER(ALL({T477}), {T477}[liq_data_extrato] >= {_dax_data(ini)} '
                 f'&& {T477}[liq_data_extrato] <= {_dax_data(fim)}), {_sel(T477, _COLS_LIQ)})')

    def item_liq(r, k, prefixo, orig):
        return {
            'id': f'{prefixo}{k[0]}-{k[1]}-{k[2]}',
            'valor': -_r2(r.get('liq_valor') or r.get('vlr_final')),
            'orig': orig, 'nlanca': f'{k[0]} {k[1]}-{k[2].zfill(2)}',
            'nome': (r.get('nome_favorecido') or r.get('nome_fornecedor') or '').strip(),
            'cliente_fornecedor': (r.get('nome_fornecedor') or '').strip(),
            'nome_favorecido': (r.get('nome_favorecido') or '').strip(),
            'cnpj_favorecido': r.get('cnpj_favorecido'), 'cnpj_fornecedor': r.get('cnpj_fornecedor'),
            'historico': f"{r.get('evento') or ''} {(r.get('historico_despesa') or '').strip()}".strip(),
            'forma': r.get('liq_formaliquid'),
        }

    componentes, outras = {}, []
    lotes = [s for s in ssw if _eh_lote(s) and de - timedelta(days=JANELA_DIAS) <= s['data'] <= ate + timedelta(days=JANELA_DIAS)]
    dias_lote = {s['data'] for s in lotes}
    com_linha = set()
    if lotes:
        cpg = dax456(f'EVALUATE SUMMARIZE(FILTER({T456}, {f} && {T456}[orig] = "CPG"), '
                     f'{T456}[ref_477_uni], {T456}[ref_477_numlancto], {T456}[ref_477_parcela])')
        com_linha = {(str(r['ref_477_uni'] or '').strip().upper(), _sem_zero(r['ref_477_numlancto']),
                      _sem_zero(r['ref_477_parcela'])) for r in cpg}
    for r in liq:
        if not r.get('liq_ban'):
            continue
        k = (str(r['uni'] or '').strip().upper(), _sem_zero(r['numlancto']), _sem_zero(r['parcela']))
        dia = _data(r['liq_data_extrato'])
        cr = chave_conta(r.get('liq_ban'), r.get('liq_agen'), r.get('liq_ctacorrent'))
        if cr == conta:
            if dia in dias_lote and k not in com_linha:
                componentes.setdefault(dia, []).append(item_liq(r, k, 'L', 'LOTE'))
        else:
            o = item_liq(r, k, 'O', 'LIQU')
            o.update({'data': dia, 'conta': cr})
            outras.append(o)
    # despesas PENDENTES do 477 com pagamento em volta do período (a fila da 476). O 477 é carregado de
    # madrugada: o que o financeiro baixar durante o dia só sai daqui na carga seguinte.
    pend = dax477(f'EVALUATE SELECTCOLUMNS(FILTER(ALL({T477}), {T477}[sit_des] = "PEND" && '
                  f'{T477}[data_pgto] >= {_dax_data(ini)} && {T477}[data_pgto] <= {_dax_data(fim)}), '
                  f'{_sel(T477, _COLS_PEND)})')
    pendentes = []
    for r in pend:
        k = (str(r['uni'] or '').strip().upper(), _sem_zero(r['numlancto']), _sem_zero(r['parcela']))
        pendentes.append({
            'id': f'P{k[0]}-{k[1]}-{k[2]}', 'data': _data(r['data_pgto']), 'valor': -_r2(r.get('vlr_final')),
            'orig': 'PEND', 'nlanca': f'{k[0]} {k[1]}-{k[2].zfill(2)}',
            'nome': (r.get('nome_favorecido') or r.get('nome_fornecedor') or '').strip(),
            'cliente_fornecedor': (r.get('nome_fornecedor') or '').strip(),
            'nome_favorecido': (r.get('nome_favorecido') or '').strip(),
            'cnpj_fornecedor': r.get('cnpj_fornecedor'), 'cnpj_favorecido': r.get('cnpj_favorecido'),
            'historico': f"{r.get('evento') or ''} {(r.get('historico_despesa') or '').strip()}".strip(),
            'vencimento': _data(r.get('vencimen')), 'aprovacao': (r.get('aprovacao') or '').strip(),
        })
    foto = dax477(f'EVALUATE ROW("foto", MAX({T477}[data_importacao]))')
    foto_477 = (foto[0].get('foto') if foto else None)
    return {'ssw': ssw, 'cobertura': cobertura, 'componentes': componentes, 'pendentes': pendentes, 'outras': outras,
            'foto_477': str(foto_477)[:16] if foto_477 else None}


def saldo_ssw(ssw, dia):
    """Saldo do SSW no fim do dia: o da última linha do dia (ou do último dia antes) pela ordem."""
    antes = [s for s in ssw if s['data'] <= dia and s.get('saldo') is not None]
    if not antes:
        return None
    return _r2(max(antes, key=lambda s: (s['data'], s.get('ordem') or 0))['saldo'])


# ── cache do BI ──────────────────────────────────────────────────────────────

_CACHE, _TRAVA, _TTL = {}, threading.Lock(), 300


def _cache(chave, gerar, ttl=_TTL):
    agora = time.time()
    with _TRAVA:
        item = _CACHE.get(chave)
        if item and agora - item[0] < ttl:
            return item[1]
    valor = gerar()
    with _TRAVA:
        _CACHE[chave] = (agora, valor)
    return valor


def _json(v):
    if isinstance(v, (date, datetime)):
        return v.isoformat()
    if isinstance(v, dict):
        return {k: _json(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_json(x) for x in v]
    if hasattr(v, 'quantize'):           # Decimal
        return float(v)
    return v


def montar(get_db, dax456, dax477, conta, de, ate, recarregar=False):
    contas = _cache('contas', lambda: contas_456(dax456), 600)
    apelido = next((c['apelido'] for c in contas if c['chave'] == conta), conta)
    if recarregar:
        with _TRAVA:
            _CACHE.pop(('bi', conta, de, ate), None)
    bi = _cache(('bi', conta, de, ate), lambda: dados_bi(dax456, dax477, conta, de, ate))
    banco, arqs, decisoes = ler_banco(get_db, conta, de, ate)
    dias_banco = set()
    for a in arqs:
        d = max(a['ini'], de)
        while d <= min(a['fim'], ate):
            dias_banco.add(d)
            d += timedelta(days=1)
    dias_banco |= {b['data'] for b in banco}
    ssw = [dict(s) for s in bi['ssw']]
    comp = {d: [dict(c) for c in cs] for d, cs in bi['componentes'].items()}
    rotulo = {c['chave']: c['apelido'] for c in contas}
    outras = [dict(o, conta_label=rotulo.get(o['conta'], o['conta'])) for o in bi.get('outras') or []]
    res = conciliar(banco, ssw, comp, decisoes, bi['cobertura'], dias_banco,
                    [dict(p) for p in bi.get('pendentes') or []], outras, pares_aprendidos(get_db))
    # saldo do banco: o do último arquivo que fecha no último dia do período com movimento
    ult = max(dias_banco) if dias_banco else None
    saldo_b = None
    for a in arqs:
        if a['saldo_final'] is not None and (a['saldo_data'] or a['fim']) == ult:
            saldo_b = _r2(a['saldo_final'])
    candidatos = [s for s in list(res['ssw'].values()) + list(res['componentes'].values())
                  + list(res['pendentes'].values()) if not s.get('usado_por') and not _eh_lote(s)]
    todos = {**res['ssw'], **res['componentes'], **res['pendentes'], **res['outras']}
    usados = {i for l in res['banco'] for i in (l.get('ssw') or [])}
    return _json({
        'ok': True, 'conta': conta, 'apelido': apelido, 'de': de, 'ate': ate,
        'cobertura_456': bi['cobertura'], 'foto_477': bi.get('foto_477'),
        'banco': res['banco'], 'sobras': res['sobras'], 'kpis': kpis(res),
        'ssw_por_id': {i: todos[i] for i in usados if i in todos},
        'candidatos': sorted(candidatos, key=lambda s: (s['data'], s.get('ordem') or 0)),
        'saldo': {'dia': ult, 'banco': saldo_b, 'ssw': saldo_ssw(bi['ssw'], ult) if ult else None},
        'arquivos': arqs, 'motivos_banco': MOTIVOS_BANCO, 'motivos_ssw': MOTIVOS_SSW,
        'dias_banco': sorted(dias_banco),
    })


# ── rotas ────────────────────────────────────────────────────────────────────

def registrar(app, page_required, dax456, dax477, get_db):
    from flask import jsonify, request, send_from_directory, session

    def _quem():
        return session.get('nome') or str(session.get('user_id') or '')

    def _dia(v, padrao=None):
        try:
            return datetime.strptime(v, '%Y-%m-%d').date() if v else padrao
        except ValueError:
            return padrao

    @app.route('/conciliacao')
    @page_required('conciliacao')
    def conciliacao_page():
        return send_from_directory('.', 'conciliacao.html')

    @app.route('/api/conciliacao/contas')
    @page_required('conciliacao')
    def api_conciliacao_contas():
        try:
            contas = _cache('contas', lambda: contas_456(dax456), 600)
            imp = contas_importadas(get_db)
            return jsonify(_json({'ok': True, 'contas': [dict(c, extrato=imp.get(c['chave'])) for c in contas]}))
        except Exception as e:
            return jsonify({'ok': False, 'error': str(e)}), 500

    @app.route('/api/conciliacao')
    @page_required('conciliacao')
    def api_conciliacao():
        conta = (request.args.get('conta') or '').strip()
        if not conta or conta.count('/') != 2:
            return jsonify({'ok': False, 'error': 'escolha a conta'}), 400
        imp = contas_importadas(get_db).get(conta)
        ate = _dia(request.args.get('ate'), imp['ate'] if imp else date.today() - timedelta(days=1))
        de = _dia(request.args.get('de'), ate)
        if de > ate:
            de, ate = ate, de
        if (ate - de).days > 62:
            return jsonify({'ok': False, 'error': 'período de no máximo 2 meses'}), 400
        try:
            return jsonify(montar(get_db, dax456, dax477, conta, de, ate, bool(request.args.get('recarregar'))))
        except Exception as e:
            return jsonify({'ok': False, 'error': str(e)}), 500

    @app.route('/api/conciliacao/importar', methods=['POST'])
    @page_required('conciliacao')
    def api_conciliacao_importar():
        arqs = request.files.getlist('arquivos')
        escolhida = (request.form.get('conta') or '').strip()
        if not arqs:
            return jsonify({'ok': False, 'error': 'nenhum arquivo'}), 400
        try:
            contas = _cache('contas', lambda: contas_456(dax456), 600)
        except Exception as e:
            return jsonify({'ok': False, 'error': f'não consegui ler as contas do 456: {e}'}), 500
        saida = []
        for f in arqs:
            item = {'arquivo': f.filename}
            try:
                bruto = f.read()
                if len(bruto) > 10 * 1024 * 1024:
                    raise ValueError('arquivo maior que 10 MB')
                ofx = ler_ofx(bruto)
                conta, opcoes = resolver_conta(ofx, contas)
                if not conta and escolhida in {c['chave'] for c in opcoes or contas}:
                    conta = escolhida
                if not conta:
                    item.update({'ok': False, 'error': f"conta do arquivo ({ofx['banco']} ag {ofx['agencia']} "
                                 f"c/c {ofx['conta']}) não bate com uma conta do SSW",
                                 'opcoes': [{'chave': c['chave'], 'apelido': c['apelido']} for c in opcoes]})
                else:
                    r = importar(get_db, ofx, conta, f.filename, _quem())
                    item.update({'ok': True, 'conta': conta, 'ini': ofx['ini'], 'fim': ofx['fim'], **r,
                                 'apelido': next((c['apelido'] for c in contas if c['chave'] == conta), conta)})
            except Exception as e:
                item.update({'ok': False, 'error': str(e)})
            saida.append(item)
        return jsonify(_json({'ok': any(x.get('ok') for x in saida), 'arquivos': saida}))

    @app.route('/api/conciliacao/acao', methods=['POST'])
    @page_required('conciliacao')
    def api_conciliacao_acao():
        b = request.get_json(silent=True) or {}
        erro, novo = gravar(get_db, b, _quem())
        if erro:
            return jsonify({'ok': False, 'error': erro}), 400
        return jsonify({'ok': True, 'id': novo})
