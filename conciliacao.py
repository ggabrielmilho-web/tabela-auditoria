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
  3. lote RET BCO: componentes do 477 contra os débitos do banco no dia — conciliado; com o lote sem fechar
     (477 mais novo que o 456), conciliado com nome/documento, valor único no dia ou a mesma quantidade
     de iguais dos dois lados; senão SUGESTÃO;
  4. soma no mesmo dia (até 4 de um lado contra 1 do outro, ou 2 × 2) — SUGESTÃO;
  5. mesmo valor em até 3 dias de diferença, com prova ou valor único — SUGESTÃO.
Fim de semana e feriado (29/12/2026): o banco só lança no próximo dia útil, então o lançamento que o SSW data de sábado,
domingo, feriado nacional ou 31/12 é comparado com o extrato desse dia útil (`dia_no_banco`). A data do SSW não muda: fica em `data_ssw`.
"Não é este" grava uma recusa, e a regra nunca mais propõe aquele par.

Sem Flask aqui em cima: `registrar()` no fim liga as rotas. A lógica (`ler_ofx`, `conciliar`) é
testável sem banco e sem BI (_teste_conciliacao.py).
"""
import hashlib
import hmac
import itertools
import json
import os
import re
import threading
import time
import unicodedata
from datetime import date, datetime, timedelta, timezone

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


def dia_no_banco(d, com_movimento=()):
    """O dia em que o banco lança o que o SSW datou de `d`: fim de semana e feriado nacional vão para o próximo dia útil.
    31/12 também: os bancos fecham para balanço no último dia do ano (financeiro, 29/12/2026). Fica só aqui, e não em
    `antecipacao.dia_util`, que calcula vencimento.
    com_movimento: dias em que o extrato desta conta TEM linha — se o banco lançou no próprio sábado, fica no sábado."""
    from antecipacao import dia_util
    while d not in com_movimento and (not dia_util(d) or (d.month, d.day) == (12, 31)):
        d += timedelta(days=1)
    return d


def _empurrar(x, com_movimento):
    """Cópia do lançamento na data do banco; a do SSW fica em `data_ssw` quando as duas são diferentes."""
    x, d = dict(x), _data(x['data'])
    if d and (novo := dia_no_banco(d, com_movimento)) != d:
        x.update({'data': novo, 'data_ssw': d})
    return x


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


DIA_SEMANA = ('seg', 'ter', 'qua', 'qui', 'sex', 'sáb', 'dom')
BRT = timezone(timedelta(hours=-3))      # sem horário de verão desde 2019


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


def transferencia_propria(b):
    """Movimento entre contas da própria empresa → destino para mostrar ('' = outra conta nossa) ou None.
    A Roadcard é a recarga do cartão de frete: no SSW entra como transferência para a conta 999 (Pambank)."""
    nome = _norm_nome((b.get('cp') or {}).get('nome') or b.get('nome'))
    if 'ROADCARD' in nome:
        return 'Pambank (cartão de frete)'
    if 'MESMA TIT' in (b.get('memo') or '').upper() or 'RIZZA TRANSP' in nome:
        return ''
    return None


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
    if s.get('transferencia_interna') and 'ROADCARD' in _norm_nome(cp['nome']) and re.search(r'CTA 999\b', str(s.get('historico') or '')):
        return 2, 'transferência Pambank'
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
              outras=None, aprendidos=None, baixadas_valem=False, dias_movimento=None):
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
    baixadas_valem  o 456 foi lido DEPOIS do 477: a pendente que já tem linha CPG aqui foi baixada nesse meio tempo e sai
                dos pendentes (senão a mesma despesa aparece duas vezes: presa na linha do banco e solta no SSW).
    dias_movimento  dias em que esta conta tem linha no extrato, mesmo fora do período da tela: neles nada é empurrado
                para o dia útil seguinte (ver dia_no_banco).
    aprendidos  {chave do nome no banco: {chave do fornecedor no SSW}} das conciliações gravadas (vale como prova).

    Devolve {'banco': [...linhas com 'status'], 'ssw': {id: linha com 'usado_por'}, 'sobras': [...]}.
    """
    B = {b['id']: dict(b, cp=contraparte(b.get('nome'), b.get('memo'))) for b in banco}
    for b in B.values():
        b['aprendidos'] = (aprendidos or {}).get(chave_nome(b['cp']['nome']), set())
    com_mov = set(dias_movimento or ()) | {b['data'] for b in B.values()}
    O = {o['id']: _empurrar(o, com_mov) for o in (outras or [])}
    S = {s['id']: _empurrar(s, com_mov) for s in ssw}
    comp = {}
    for dia, lista in (componentes or {}).items():
        for c in lista:
            comp[c['id']] = _empurrar(dict(c, data=dia, componente=True), com_mov)
    P = {p['id']: _empurrar(dict(p, pendente=True), com_mov) for p in (pendentes or [])}
    # despesa que já foi baixada (saiu do PEND) aparece no 456 como CPG com a mesma chave do 477: um vínculo
    # gravado com a pendente passa sozinho para a linha baixada — vira "Conciliado" no dia seguinte
    cpg_por_chave = {}
    for s in S.values():
        if s.get('ref_477_numlancto'):
            k = f"P{str(s.get('ref_477_uni') or '').strip().upper()}-{_sem_zero(s['ref_477_numlancto'])}-" \
                f"{_sem_zero(s.get('ref_477_parcela'))}"
            cpg_por_chave[k] = s['id']
    if baixadas_valem:
        P = {k: p for k, p in P.items() if k not in cpg_por_chave}

    def atual(x):
        """A mesma despesa troca de id no caminho: pendente (P) → baixada no 477 (L) → linha CPG do 456. O vínculo
        gravado acompanha; senão, entre a baixa e o 456 da madrugada, o que a pessoa confirmou ficava solto."""
        if x in P or x in S or x in comp or x[:1] not in ('P', 'L'):
            return x
        if f'P{x[1:]}' in cpg_por_chave:
            return cpg_por_chave[f'P{x[1:]}']
        return f'L{x[1:]}' if f'L{x[1:]}' in comp else x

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
        # a pessoa vê que a baixa é de outro dia (os pendentes ainda não têm baixa: a data deles é a de pagamento)
        no_ssw = sorted({x['data_ssw'] for x in (S.get(i) or comp.get(i) or O.get(i) or {} for i in sids) if x.get('data_ssw')})
        if no_ssw and prova != 'manual':
            prova += ' · no SSW em ' + ' e '.join(f'{d:%d/%m} ({DIA_SEMANA[d.weekday()]})' for d in no_ssw)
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
            sids = [atual(x) for x in (d.get('ssw') or [])]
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

    def tem_pendente_com_prova(b):
        return any(p['id'] not in usado_s and _r2(p['valor']) == b['valor'] and (b['id'], p['id']) not in recusas
                   and abs((_data(p['data']) - b['data']).days) <= JANELA_CANDIDATOS and _prova(b, p)[0] for p in P.values())

    # 3. lote que NÃO fecha com o 477. O normal é o 477 estar mais novo que o 456 (baixou e atualizou o 477 no mesmo
    # dia; o 456 só vem de madrugada): a despesa está baixada nesta conta, neste dia e com este valor, então vale a
    # mesma régua da regra 2 — nome/documento, valor único no dia ou a mesma quantidade de iguais dos dois lados =
    # conciliado; quantidade diferente e sem prova = sugestão.
    # Até 16/12/2026 tudo virava sugestão: uma baixa do dia derrubava até o que já estava conciliado.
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
            # o PIX que tem a despesa DELE pendente, com o nome, não disputa a baixa de outra pessoa só pelo valor
            iguais = len(bs)
            bs = [b for b in bs if any(_prova(b, c)[0] for c in por_v_c[v] if (b['id'], c['id']) not in recusas)
                  or not tem_pendente_com_prova(b)]
            pares = _parear(bs, por_v_c[v], recusas)
            com_prova = sum(1 for _, _, rot in pares if rot)
            # tirando os que têm nome, sobrou a mesma quantidade dos dois lados (2 boletos de 500 e 2 baixas de 500):
            # estão todos baixados, e qual é de qual não muda nada. Par recusado pela pessoa deixa a conta aberta.
            empata = len(bs) == len(por_v_c[v]) == len(pares)
            for b, c, rot in pares:
                if fecha:
                    status, prova = 'ok', 'lote RET BCO' + (f' · {rot}' if rot else '')
                elif rot or empata:
                    status = 'ok'
                    prova = 'baixada no 477 · ' + (rot or ('valor único no dia' if len(pares) == 1 == iguais else
                                                           f'{len(pares) - com_prova} iguais no dia, todos baixados'
                                                           if len(pares) - com_prova > 1 else 'a única que sobrou com este valor'))
                    # concilia, mas a pessoa vê: o banco mostra um nome e o SSW outro (pode ser a conta de um parente)
                    if not rot and len(_tokens(b['cp']['nome'])) >= 2:
                        prova += ' · nome diferente no banco'
                else:
                    status, prova = 'sug', 'baixada no 477 · só o valor (há iguais no dia)'
                casar([b['id']], [c['id']], status, prova)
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

    def por_perto(b, p):
        return abs((_data(p['data']) - b['data']).days) <= JANELA_CANDIDATOS

    def pendentes_iguais(b):
        return [p for p in P.values() if p['id'] not in usado_s and _r2(p['valor']) == b['valor']
                and por_perto(b, p) and (b['id'], p['id']) not in recusas]

    def somar(deixar_pendentes):
        """deixar_pendentes: a linha que tem despesa pendente do mesmo valor fica para a regra 6. Uma despesa igual vale
        mais que uma soma (17/12/2026: 420 + 480 + 600, cada um com a sua despesa, viraram os 1.500 de outra)."""
        def linhas_b(dia):
            return [b for b in livres_b(dia) if not (deixar_pendentes and pendentes_iguais(b))]

        for dia in dias:
            if len(linhas_b(dia)) > MAX_RESTO_GRUPO or len(ssw_do_dia(dia)) > MAX_RESTO_GRUPO:
                continue
            # várias linhas do banco = 1 lançamento do SSW
            for alvo in ssw_do_dia(dia):
                combo = achar_soma(alvo, linhas_b(dia))
                if combo:
                    casar([b['id'] for b in combo], [alvo['id']], 'sug', f'soma de {len(combo)} no banco')
            # 1 linha do banco = vários lançamentos do SSW
            for alvo in linhas_b(dia):
                combo = achar_soma(alvo, ssw_do_dia(dia))
                if combo:
                    casar([alvo['id']], [s['id'] for s in combo], 'sug', f'soma de {len(combo)} no SSW')
            # 2 × 2 (ex.: dois débitos de TD no banco = linha do retorno + tarifa no SSW)
            bs = linhas_b(dia)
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

    somar(True)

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
        if peso or (len(perto) == 1 and not tem_pendente_com_prova(b)):
            dias_ = (_data(s.get('data_ssw') or s['data']) - b['data']).days
            casar([b['id']], [s['id']], 'sug',
                  f'mesmo valor {abs(dias_)} dia(s) {"depois" if dias_ > 0 else "antes"}' + (f' · {rot}' if rot else ''))

    for dia in abertos:
        if all(c['id'] in usado_s for c in comp.values() if c['data'] == dia):
            for s in S.values():
                if _eh_lote(s) and _data(s['data']) == dia and s['id'] not in usado_s:
                    usado_s[s['id']] = 'lote'

    # 6. pago no banco e PENDENTE no 477 — a fila da 476
    # primeiro quem tem prova; o que for só pelo valor escolhe entre o que sobrou
    for so_valor in (False, True):
        for b in sorted([x for x in livres_b() if x['valor'] < 0], key=lambda x: x['ordem']):
            cands = pendentes_iguais(b)
            if not cands:
                continue
            prov = sorted(((p, _prova(b, p)) for p in cands),
                          key=lambda x: (-x[1][0], abs((_data(x[0]['data']) - b['data']).days)))
            p, (peso, rot) = prov[0]
            no_dia = [x for x in cands if _data(x['data']) == b['data']]
            if peso:
                casar([b['id']], [p['id']], 'baixar', f'pendente no 477 · {rot}')
            elif so_valor and len(cands) == 1:
                casar([b['id']], [p['id']], 'sug', 'pendente no 477 · só o valor')
            elif so_valor and len(no_dia) == 1:
                casar([b['id']], [no_dia[0]['id']], 'sug', 'pendente no 477 · só o valor, a única com pagamento no dia')
    # várias parcelas do MESMO fornecedor pagas numa saída só (ex.: duas contas da mesma empresa num boleto)
    for b in sorted([x for x in livres_b() if x['valor'] < 0], key=lambda x: x['ordem']):
        por_forn = {}
        for p in P.values():
            if p['id'] not in usado_s and por_perto(b, p) and _r2(p['valor']) < 0:
                k = _dig(p.get('cnpj_fornecedor')) or _norm_nome(p.get('cliente_fornecedor'))
                por_forn.setdefault(k, []).append(p)
        for k, ps in por_forn.items():
            if not k or len(ps) < 2 or len(ps) > MAX_RESTO_GRUPO:
                continue
            combo = achar_soma(b, ps)
            if combo:
                casar([b['id']], [p['id'] for p in combo], 'sug', f'soma de {len(combo)} pendentes do mesmo fornecedor')
                break

    somar(False)                      # o que nem assim achou a sua despesa ainda pode ser soma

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
            destino = transferencia_propria(b)
            if destino is not None:
                # não é despesa: no SSW é um lançamento "TRANSF CTA … P CTA …", que concilia quando o 456 trouxer
                res[bid].update({'status': 'transf', 'ssw': [], 'destino': destino})
            else:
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
    return {k: d.get(k) for k in ('id', 'acao', 'motivo', 'obs', 'quem', 'quando', 'juro', 'desconto')}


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
        'transf': soma([x for x in L if x['status'] == 'transf']),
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
-- anotação do financeiro na linha (16/12/2026): "aguardando envio do recibo". Não muda a conciliação nem o robô
CREATE TABLE IF NOT EXISTS conc_nota (
    id SERIAL PRIMARY KEY,
    conta TEXT NOT NULL,
    tipo TEXT NOT NULL,                -- banco (linha do extrato) | ssw (lançamento da lista "No SSW e não no banco")
    alvo TEXT NOT NULL,                -- fitid ou id do lançamento: não muda quando a linha muda de situação
    texto TEXT NOT NULL,
    quem TEXT, quando TIMESTAMPTZ DEFAULT now(),
    apagado_por TEXT, apagado_em TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS conc_nota_alvo ON conc_nota (conta, tipo, alvo) WHERE apagado_em IS NULL;
-- robô do SLTBL-10 (14/12/2026): o painel guarda o pedido, o servidor da empresa pergunta a cada minuto
CREATE TABLE IF NOT EXISTS conc_robo_pedido (
    id SERIAL PRIMARY KEY,
    tipo TEXT NOT NULL,                -- fila (estornos + baixas marcados) | 477 (recarregar o 477 + o BI)
    status TEXT NOT NULL DEFAULT 'fila',   -- fila | rodando | ok | parou | erro | expirado
    pedido_por TEXT, pedido_em TIMESTAMPTZ DEFAULT now(),
    iniciado_em TIMESTAMPTZ, fim_em TIMESTAMPTZ,
    resultado TEXT, resumo JSONB, saida TEXT
);
-- uma despesa marcada para o robô: baixar (pendente no 477, paga no banco) ou estornar (baixada na conta errada)
CREATE TABLE IF NOT EXISTS conc_robo_item (
    id SERIAL PRIMARY KEY,
    acao TEXT NOT NULL,                -- baixar | estornar
    ref TEXT NOT NULL,                 -- P<uni>-<nl>-<parc> (pendente) | O<uni>-<nl>-<parc> (baixada em outra conta)
    conta TEXT NOT NULL,               -- conta do extrato (onde o dinheiro saiu)
    banco TEXT[] NOT NULL DEFAULT '{}',    -- linha(s) do banco que a despesa explica
    uni TEXT, numlancto TEXT, parcela TEXT,
    valor NUMERIC(16,2), data_banco DATE,
    dados JSONB,
    estado TEXT NOT NULL DEFAULT 'marcado',  -- marcado | pedido | feito | ja_estava | parou | cancelado
    motivo TEXT, detalhe JSONB,
    pedido_id INT REFERENCES conc_robo_pedido(id),
    marcado_por TEXT, marcado_em TIMESTAMPTZ DEFAULT now(),
    atualizado_em TIMESTAMPTZ DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS conc_robo_item_vivo ON conc_robo_item (acao, ref) WHERE estado IN ('marcado', 'pedido');
CREATE INDEX IF NOT EXISTS conc_robo_item_banco ON conc_robo_item USING GIN (banco);
CREATE TABLE IF NOT EXISTS conc_robo_visto (
    id INT PRIMARY KEY, visto_em TIMESTAMPTZ, maquina TEXT
);
-- simular: o robô confere no SSW e preenche, mas não aperta o ► / Estornar (molde do Simular da 475)
ALTER TABLE conc_robo_pedido ADD COLUMN IF NOT EXISTS simular BOOLEAN NOT NULL DEFAULT FALSE;
-- 18/12/2026: o banco pagou a parcela + juros (ou com desconto): a conciliação à mão guarda a diferença e o robô lança na 476
ALTER TABLE conc_decisao ADD COLUMN IF NOT EXISTS juro NUMERIC(16,2);
ALTER TABLE conc_decisao ADD COLUMN IF NOT EXISTS desconto NUMERIC(16,2);
-- 477: depois que o servidor da empresa recarrega o banco, o PAINEL pede a atualização do DRE no Power BI
ALTER TABLE conc_robo_pedido ADD COLUMN IF NOT EXISTS bi_status TEXT;     -- rodando | ok | erro
ALTER TABLE conc_robo_pedido ADD COLUMN IF NOT EXISTS bi_pedido_em TIMESTAMPTZ;
ALTER TABLE conc_robo_pedido ADD COLUMN IF NOT EXISTS bi_fim_em TIMESTAMPTZ;
ALTER TABLE conc_robo_pedido ADD COLUMN IF NOT EXISTS bi_msg TEXT;
-- 16/12: o botão carrega 477 + 456; cada um tem o seu modelo no BI: {"dre": "rodando|ok|erro", "contabil": …}
ALTER TABLE conc_robo_pedido ADD COLUMN IF NOT EXISTS bi_alvos JSONB;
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
            cur.execute("""SELECT id, acao, banco, ssw, motivo, obs, quem, quando, juro, desconto FROM conc_decisao
                           WHERE conta = %s AND ativo ORDER BY quando, id""", (conta,))
            decisoes = [dict(zip(('id', 'acao', 'banco', 'ssw', 'motivo', 'obs', 'quem', 'quando', 'juro', 'desconto'), r))
                        for r in cur.fetchall()]
        return banco, arqs, decisoes
    finally:
        conn.close()


def dias_com_movimento(get_db, conta, de, ate):
    """Os dias em que o extrato anexado desta conta tem linha, com folga em volta do período da tela."""
    conn = get_db()
    try:
        _garantir(conn)
        with conn.cursor() as cur:
            folga = timedelta(days=JANELA_CANDIDATOS)
            cur.execute('SELECT DISTINCT data FROM conc_banco WHERE conta = %s AND data BETWEEN %s AND %s',
                        (conta, de - folga, ate + folga))
            return {r[0] for r in cur.fetchall()}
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
                               WHERE id = %s AND conta = %s AND ativo RETURNING banco""",
                            (quem, int(b.get('id') or 0), conta))
                r = cur.fetchone()
                if not r:
                    return 'decisão não encontrada (já desfeita?)', None
                erro = _robo_soltar(cur, conta, r[0], quem)
                if erro:
                    return erro, None
                conn.commit()
                return None, None
            juro = desconto = None
            if acao == 'vincular':
                if not bancos or not ssws:
                    return 'escolha a linha do banco e o(s) lançamento(s) do SSW', None
                try:
                    juro = _r2(b.get('juro')) if b.get('juro') else None
                    desconto = _r2(b.get('desconto')) if b.get('desconto') else None
                except (TypeError, ValueError):
                    return 'juros/desconto inválido', None
                if (juro and juro < 0) or (desconto and desconto < 0) or (juro and desconto):
                    return 'informe juros OU desconto, positivo', None
                if (juro or desconto) and (len(ssws) != 1 or not ssws[0].startswith('P')):
                    return 'juros/desconto só com UMA despesa pendente no 477', None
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
            erro = _robo_soltar(cur, conta, bancos, quem, ssws if acao == 'recusar' else None)
            if erro:
                return erro, None
            if acao in ('vincular', 'marcar'):
                # um movimento só tem uma decisão ativa: a nova substitui a anterior
                cur.execute("""UPDATE conc_decisao SET ativo = FALSE, desfeito_por = %s, desfeito_em = now()
                               WHERE conta = %s AND ativo AND acao IN ('vincular', 'marcar')
                                 AND (banco && %s::text[] OR ssw && %s::text[])""", (quem, conta, bancos, ssws))
            cur.execute("""INSERT INTO conc_decisao (conta, acao, banco, ssw, motivo, obs, quem, juro, desconto)
                           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
                        (conta, acao, bancos, ssws, b.get('motivo') or None, (b.get('obs') or '').strip() or None,
                         quem, juro, desconto))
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


# ── anotações (16/12/2026) ───────────────────────────────────────────────────

NOTA_MAX = 500


def notas_das_linhas(cur, conta, banco_ids, ssw_ids):
    """As anotações ativas das linhas na tela, da mais nova para a mais antiga."""
    cur.execute("""SELECT id, tipo, alvo, texto, quem, quando FROM conc_nota
                    WHERE conta = %s AND apagado_em IS NULL
                      AND ((tipo = 'banco' AND alvo = ANY(%s)) OR (tipo = 'ssw' AND alvo = ANY(%s)))
                    ORDER BY id DESC""", (conta, list(banco_ids), list(ssw_ids)))
    return [dict(zip(('id', 'tipo', 'alvo', 'texto', 'quem', 'quando'), r)) for r in cur.fetchall()]


def notas_sugestoes(cur, n=12):
    """Os textos mais usados nos últimos 90 dias: a pessoa escolhe em vez de digitar de novo."""
    cur.execute("""SELECT MIN(texto) FROM conc_nota
                    WHERE quando > now() - INTERVAL '90 days' AND length(texto) <= 80
                    GROUP BY lower(texto) ORDER BY COUNT(*) DESC, MAX(quando) DESC LIMIT %s""", (n,))
    return [r[0] for r in cur.fetchall()]


def gravar_nota(cur, b, quem):
    """Anota ({conta, tipo, alvo, texto}) ou apaga ({conta, apagar: id}; fica no banco com quem apagou). → erro ou None."""
    conta = str(b.get('conta') or '').strip()
    if not conta:
        return 'informe a conta'
    if b.get('apagar') is not None:
        if not isinstance(b['apagar'], int):
            return 'anotação inválida'
        cur.execute("""UPDATE conc_nota SET apagado_por = %s, apagado_em = now()
                        WHERE id = %s AND conta = %s AND apagado_em IS NULL""", (quem, b['apagar'], conta))
        return None if cur.rowcount else 'anotação não encontrada (já apagada?)'
    tipo, alvo = b.get('tipo'), str(b.get('alvo') or '').strip()
    texto = ' '.join(str(b.get('texto') or '').split())
    if tipo not in ('banco', 'ssw') or not alvo or len(alvo) > 200:
        return 'informe a linha'
    if not texto:
        return 'escreva a anotação'
    if len(texto) > NOTA_MAX:
        return f'anotação com mais de {NOTA_MAX} letras'
    if tipo == 'banco':
        cur.execute('SELECT 1 FROM conc_banco WHERE conta = %s AND fitid = %s', (conta, alvo))
        if not cur.fetchone():
            return 'linha do banco não encontrada'
    cur.execute('INSERT INTO conc_nota (conta, tipo, alvo, texto, quem) VALUES (%s,%s,%s,%s,%s)',
                (conta, tipo, alvo, texto, quem))
    return None


# ── robô do SLTBL-10 (14/12/2026) ────────────────────────────────────────────
# Pedido do Gabriel: o financeiro marca na tela o que o robô faz no SSW — em cima, as despesas "A baixar na 476"
# (o resto fica pendente de propósito); embaixo, as baixas automáticas lançadas na conta errada ("Baixado em outra
# conta"), para ESTORNAR (só estornar: ela passa em todos os bancos e depois concilia). E um botão que recarrega o
# 477 inteiro + o Power BI, para enxergar o lançamento que ela acabou de criar.
# O painel (nuvem) não alcança o SLTBL-10: o servidor da empresa pergunta a cada minuto (molde da 475 pelo painel).
# Cada despesa volta com o resultado dela assim que o robô termina, então rodar parcial e de novo só pega o que falta.
ROBO_TIPOS = ('fila', '477')
ROBO_FIM = ('ok', 'parou', 'erro')
ROBO_ITEM_FIM = ('feito', 'ja_estava', 'parou')
ROBO_FILA_EXPIRA_MIN = 10                         # ninguém pegou (servidor desligado / tarefa parada)
ROBO_RODANDO_EXPIRA_MIN = {'fila': 90, '477': 150}   # pegou e não respondeu (o 477 inteiro + o BI demoram)
_RE_REF = re.compile(r'^([PO])([A-Z0-9]+)-(\d+)-(\d+)$')


def chave_robo_ok(recebida):
    """O robô do SLTBL-10 entra pelo cabeçalho X-Robo-Chave: CONC_ROBO_CHAVE ou, sem ela, a mesma dos comprovantes
    (COMPROV_ROBO_CHAVE, que já está no .env dos dois lados). Sem nenhuma, ninguém entra."""
    esperada = os.getenv('CONC_ROBO_CHAVE') or os.getenv('COMPROV_ROBO_CHAVE') or ''
    return len(esperada) >= 32 and hmac.compare_digest(str(recebida or ''), esperada)


def _robo_limpar(cur):
    """Pedido que ninguém pegou expira; o que pegou e sumiu vira erro. As despesas dele voltam a ficar marcadas."""
    cur.execute(f"""UPDATE conc_robo_pedido SET status = 'expirado', fim_em = now(),
                           resultado = 'o servidor da empresa não pegou o pedido em {ROBO_FILA_EXPIRA_MIN} min'
                     WHERE status = 'fila' AND pedido_em < now() - INTERVAL '{ROBO_FILA_EXPIRA_MIN} minutes'
                 RETURNING id""")
    ids = [r[0] for r in cur.fetchall()]
    for tipo, mins in ROBO_RODANDO_EXPIRA_MIN.items():
        cur.execute(f"""UPDATE conc_robo_pedido SET status = 'erro', fim_em = now(),
                               resultado = 'o servidor da empresa não respondeu em {mins} min'
                         WHERE status = 'rodando' AND tipo = %s AND iniciado_em < now() - INTERVAL '{mins} minutes'
                     RETURNING id""", (tipo,))
        ids += [r[0] for r in cur.fetchall()]
    if ids:
        _robo_devolver(cur, ids, 'o pedido não terminou (servidor parado?)')


def _robo_devolver(cur, pedido_ids, motivo):
    """Despesa que estava no pedido e o robô não chegou nela volta para 'marcado' — entra no próximo."""
    cur.execute("""UPDATE conc_robo_item SET estado = 'marcado', pedido_id = NULL, motivo = %s, atualizado_em = now()
                    WHERE estado = 'pedido' AND pedido_id = ANY(%s)""", (motivo, list(pedido_ids)))


def _parse_ref(ref):
    m = _RE_REF.match(str(ref or ''))
    return (m.group(1), m.group(2), m.group(3), m.group(4)) if m else None


def itens_para_marcar(res_montar, conta, banco_id, acao, ja_tirou=False, ja_aprovou=False):
    """Da tela montada, as despesas que a linha do banco manda para o robô. → (erro, [itens]).
    Despesa presa em remessa não vai, a menos que a pessoa diga que já tirou no 475 (`ja_tirou`): o B da tela é da
    última carga do 477 e pode estar velho. O mesmo vale para a que falta aprovar (`ja_aprovou`)."""
    l = next((x for x in res_montar['banco'] if x['id'] == banco_id), None)
    if not l:
        return 'linha do banco não encontrada neste período', []
    prefixo = {'baixar': 'P', 'estornar': 'O'}.get(acao)
    if not prefixo:
        return 'ação desconhecida', []
    if (acao == 'baixar' and l['status'] != 'baixar') or (acao == 'estornar' and l['status'] != 'outra'):
        return f'esta linha está como "{l["status"]}" agora — recarregue a tela', []
    por_id = res_montar.get('ssw_por_id') or {}
    itens = []
    for ref in l.get('ssw') or []:
        p = _parse_ref(ref)
        if not p or p[0] != prefixo:
            continue
        s = por_id.get(ref) or {}
        if acao == 'baixar' and s.get('remessa') and not ja_tirou:
            return f'a despesa {s.get("nlanca") or ref[1:]} está na remessa {s["remessa"]} — tire no 475 antes de baixar', []
        if acao == 'baixar' and s.get('falta_aprovar') and not ja_aprovou:
            return f'a despesa {s.get("nlanca") or ref[1:]} não está aprovada no SSW — aprove antes de baixar', []
        valor = abs(_r2(s.get('valor')))
        b, a, c = conta.split('/')
        dados = {'nlanca': s.get('nlanca'), 'fornecedor': s.get('cliente_fornecedor'),
                 'favorecido': s.get('nome_favorecido'), 'historico': s.get('historico'),
                 'banco_memo': l.get('memo'), 'banco_valor': l.get('valor'), 'banco_quem': (l.get('contraparte') or {}).get('nome')}
        if acao == 'baixar':
            dados.update({'conta_banco': b, 'conta_agencia': a, 'conta_numero': c, 'conta_label': res_montar.get('apelido'),
                          'data_pgto_477': s.get('data_ssw') or s.get('data'), 'aprovacao': s.get('aprovacao'), 'remessa': s.get('remessa'),
                          # o 477 não traz o dígito da agência e da conta: o robô copia de uma despesa já
                          # liquidada nesta conta (só abre e lê; nunca aperta nada nela)
                          'modelo': res_montar.get('modelo_conta')})
        else:
            dados.update({'conta_errada': s.get('conta'), 'conta_errada_label': s.get('conta_label'),
                          'data_extrato_477': s.get('data_ssw') or s.get('data'), 'forma': s.get('forma'),
                          'conta_certa': conta, 'conta_certa_label': res_montar.get('apelido')})
        itens.append({'ref': ref, 'uni': p[1], 'numlancto': p[2], 'parcela': p[3], 'valor': valor,
                      'data_banco': l['data'], 'banco': list(l.get('banco_grupo') or [l['id']]), 'dados': dados})
    if not itens:
        return 'nenhuma despesa desta linha vai para o robô', []
    # juros/desconto gravados na conciliação à mão (18/12/2026): o robô lança na 476 e o líquido fica igual ao banco
    dec = l.get('decisao') or {}
    if acao == 'baixar' and (dec.get('juro') or dec.get('desconto')):
        if len(itens) != 1:
            return 'juros/desconto só com UMA despesa pendente na linha', []
        itens[0]['dados'].update({'juro': _r2(dec.get('juro') or 0), 'desconto': _r2(dec.get('desconto') or 0)})
    return None, itens


def ref_estorno_sobra(s):
    """Linha "Só no SSW" que dá para estornar: CPG de despesa do 477 baixada nesta conta. → ref 'O…' ou None."""
    if s.get('orig') != 'CPG' or s.get('status') != 'sobra' or _r2(s.get('valor')) >= 0 or not s.get('ref_477_numlancto'):
        return None
    return f"O{str(s.get('ref_477_uni') or '').strip().upper()}-{_sem_zero(s['ref_477_numlancto'])}-" \
           f"{_sem_zero(s.get('ref_477_parcela'))}"


def itens_para_estornar_sobra(res_montar, conta, ssw_id):
    """21/12/2026: a baixa está no SSW desta conta e o dinheiro não saiu daqui (não há linha no banco): o robô estorna
    e a despesa volta a ficar pendente no 477. → (erro, [item])."""
    s = next((x for x in res_montar.get('sobras') or [] if x['id'] == ssw_id), None)
    if not s:
        return 'esta linha não está mais em "Só no SSW" — recarregue a tela', []
    ref = ref_estorno_sobra(s)
    if not ref:
        return 'só dá para estornar baixa de despesa (CPG do 477) que está só no SSW', []
    p = _parse_ref(ref)
    return None, [{'ref': ref, 'uni': p[1], 'numlancto': p[2], 'parcela': p[3], 'valor': abs(_r2(s.get('valor'))),
                   'data_banco': s['data'], 'banco': [],
                   'dados': {'nlanca': s.get('nlanca'), 'fornecedor': s.get('cliente_fornecedor'),
                             'historico': s.get('historico'), 'ssw_id': ssw_id, 'sem_banco': True,
                             'conta_errada': conta, 'conta_errada_label': res_montar.get('apelido'), 'conta_certa': None,
                             'data_extrato_477': s.get('data_ssw') or s.get('data')}}]


def robo_marcar(cur, conta, acao, itens, quem):
    """Marca as despesas de uma linha do banco. Uma despesa só fica marcada uma vez (índice conc_robo_item_vivo)."""
    _robo_limpar(cur)
    refs = [i['ref'] for i in itens]
    cur.execute("""SELECT ref, estado, conta FROM conc_robo_item
                    WHERE acao = %s AND ref = ANY(%s) AND estado IN ('marcado', 'pedido')""", (acao, refs))
    ja = cur.fetchall()
    if any(r[1] == 'pedido' for r in ja):
        return 'o robô já está com esta despesa no pedido em andamento'
    if any(r[2] != conta for r in ja):
        return 'esta despesa já está marcada no extrato de outra conta'
    for i in itens:
        cur.execute("""INSERT INTO conc_robo_item (acao, ref, conta, banco, uni, numlancto, parcela, valor, data_banco,
                                                   dados, marcado_por)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                       ON CONFLICT (acao, ref) WHERE estado IN ('marcado', 'pedido') DO UPDATE
                          SET banco = EXCLUDED.banco, valor = EXCLUDED.valor, data_banco = EXCLUDED.data_banco,
                              dados = EXCLUDED.dados, marcado_por = EXCLUDED.marcado_por, atualizado_em = now()""",
                    (acao, i['ref'], conta, i['banco'], i['uni'], i['numlancto'], i['parcela'], i['valor'],
                     i['data_banco'], json.dumps(_json(i['dados']), ensure_ascii=False), quem))
    return None


def _robo_soltar(cur, conta, bancos, quem, refs=None):
    """A decisão da linha mudou (desfeita, recusada ou trocada): o que estava marcado por ela sai da fila do robô.
    Com o robô já rodando nela, devolve o erro — quem chama não grava."""
    if not bancos:
        return None
    onde, args = 'conta = %s AND banco && %s::text[]', [conta, list(bancos)]
    if refs:
        onde, args = onde + ' AND ref = ANY(%s)', args + [list(refs)]
    cur.execute(f"SELECT 1 FROM conc_robo_item WHERE {onde} AND estado = 'pedido' LIMIT 1", args)
    if cur.fetchone():
        return 'o robô está com esta despesa agora — espere ele terminar'
    cur.execute(f"""UPDATE conc_robo_item SET estado = 'cancelado', motivo = %s, atualizado_em = now()
                     WHERE {onde} AND estado = 'marcado'""", [f'a conciliação mudou ({quem})'] + args)
    return None


def robo_marcar_confirmada(get_db, tela, conta, banco_id, quem):
    """Linha confirmada que virou "A baixar na 476" já entra marcada para o robô. → (marcou?, aviso ou None)."""
    l = next((x for x in tela['banco'] if x['id'] == banco_id), None)
    if not l or l['status'] != 'baixar':
        return False, None                      # o par já estava baixado: não há o que mandar para o robô
    erro, itens = itens_para_marcar(tela, conta, banco_id, 'baixar')
    if erro:
        return False, erro
    prontas = {i['ref'] for i in tela.get('robo_itens') or []
               if i['acao'] == 'baixar' and i['estado'] in ('feito', 'ja_estava')}
    itens = [i for i in itens if i['ref'] not in prontas]
    if not itens:
        return False, None
    erro = _com_cursor(get_db, lambda cur: robo_marcar(cur, conta, 'baixar', itens, quem))
    return not erro, erro


def robo_desmarcar(cur, conta, banco_id=None, acao=None, item_id=None, quem=None):
    """Tira da fila o que ainda não foi para o robô (pela linha do banco ou pelo id do item)."""
    if item_id:
        cur.execute("""UPDATE conc_robo_item SET estado = 'cancelado', motivo = %s, atualizado_em = now()
                        WHERE id = %s AND estado = 'marcado'""", (f'tirado por {quem}' if quem else None, int(item_id)))
    else:
        cur.execute("""UPDATE conc_robo_item SET estado = 'cancelado', motivo = %s, atualizado_em = now()
                        WHERE conta = %s AND acao = %s AND %s = ANY(banco) AND estado = 'marcado'""",
                    (f'tirado por {quem}' if quem else None, conta, acao, banco_id))
    if not cur.rowcount:
        return 'nada para tirar (o robô já pegou?)'
    return None


def robo_pedir(cur, tipo, quem, simular=False, conta=None, de=None, ate=None):
    """Põe um pedido na fila → id. ValueError com a explicação quando não pode.
    simular (só no 'fila'): o robô abre cada despesa, confere e preenche, mas não grava nada no SSW.
    conta/de/ate (obrigatórios no 'fila'): roda só o que foi marcado no extrato que está na tela; o resto continua
    marcado (17/12/2026: quem rodou o dia 15 levou junto, sem saber, 11 baixas marcadas no dia 14)."""
    if tipo not in ROBO_TIPOS:
        raise ValueError('Pedido inválido.')
    if tipo == 'fila' and not (conta and de and ate):
        raise ValueError('A tela mudou: o robô agora roda só o dia selecionado. Aperte Ctrl+F5 e peça de novo.')
    cur.execute('LOCK TABLE conc_robo_pedido IN SHARE ROW EXCLUSIVE MODE')    # dois cliques juntos = um pedido só
    _robo_limpar(cur)
    cur.execute("SELECT pedido_por FROM conc_robo_pedido WHERE tipo = %s AND status IN ('fila', 'rodando') LIMIT 1", (tipo,))
    r = cur.fetchone()
    if r:
        raise ValueError(('A atualização do 477 e do 456' if tipo == '477' else 'O robô') +
                         f' já foi pedido por {r[0] or "alguém"} e ainda não terminou — espere ele terminar.')
    if tipo == 'fila':
        onde, args = "estado = 'marcado' AND conta = %s AND data_banco BETWEEN %s AND %s", (conta, de, ate)
        cur.execute(f'SELECT count(1) FROM conc_robo_item WHERE {onde}', args)
        if not cur.fetchone()[0]:
            raise ValueError('Nenhuma despesa marcada para o robô no dia que está na tela.')
    cur.execute("INSERT INTO conc_robo_pedido (tipo, pedido_por, simular) VALUES (%s, %s, %s) RETURNING id",
                (tipo, (quem or '')[:80] or None, bool(simular) and tipo == 'fila'))
    pid = cur.fetchone()[0]
    if tipo == 'fila':
        cur.execute(f"""UPDATE conc_robo_item SET estado = 'pedido', pedido_id = %s, motivo = NULL, atualizado_em = now()
                        WHERE {onde}""", (pid, *args))
    return pid


def _item_robo(r):
    return {'id': r[0], 'acao': r[1], 'ref': r[2], 'conta': r[3], 'banco': list(r[4] or []), 'uni': r[5],
            'numlancto': r[6], 'parcela': r[7], 'valor': r[8], 'data_banco': r[9], 'dados': r[10] or {},
            'estado': r[11], 'motivo': r[12], 'detalhe': r[13], 'pedido_id': r[14], 'marcado_por': r[15],
            'marcado_em': r[16], 'atualizado_em': r[17]}


_COLS_ITEM = """id, acao, ref, conta, banco, uni, numlancto, parcela, valor, data_banco, dados, estado, motivo, detalhe,
                pedido_id, marcado_por, marcado_em, atualizado_em"""


def robo_proximo(cur, maquina=None, tipos=ROBO_TIPOS):
    """O servidor da empresa pergunta: marca que está vivo e pega o pedido mais antigo da fila (ou None).
    Num pedido 'fila' vão junto as despesas — os estornos primeiro (ela estorna tudo e depois concilia)."""
    cur.execute("""INSERT INTO conc_robo_visto (id, visto_em, maquina) VALUES (1, now(), %s)
                   ON CONFLICT (id) DO UPDATE SET visto_em = now(), maquina = EXCLUDED.maquina""", ((maquina or '')[:60],))
    _robo_limpar(cur)
    cur.execute("""UPDATE conc_robo_pedido SET status = 'rodando', iniciado_em = now()
                    WHERE id = (SELECT id FROM conc_robo_pedido WHERE status = 'fila' AND tipo = ANY(%s) ORDER BY id LIMIT 1
                                FOR UPDATE SKIP LOCKED)
                RETURNING id, tipo, pedido_por, simular""", (list(tipos),))
    r = cur.fetchone()
    if not r:
        return None
    ped = {'id': r[0], 'tipo': r[1], 'pedido_por': r[2], 'simular': bool(r[3])}
    if r[1] == 'fila':
        cur.execute(f"""SELECT {_COLS_ITEM} FROM conc_robo_item WHERE pedido_id = %s AND estado = 'pedido'
                         ORDER BY CASE acao WHEN 'estornar' THEN 0 ELSE 1 END, data_banco, id""", (r[0],))
        ped['itens'] = [_item_robo(x) for x in cur.fetchall()]
    return ped


def robo_item(cur, pedido_id, item_id, estado, motivo=None, detalhe=None):
    """O robô devolve UMA despesa assim que termina ela (se cair no meio, o que já fez fica gravado)."""
    if estado not in ROBO_ITEM_FIM:
        raise ValueError('Estado inválido.')
    if detalhe is not None and not isinstance(detalhe, dict):
        raise ValueError('Detalhe inválido.')
    cur.execute("""UPDATE conc_robo_item SET estado = %s, motivo = %s, detalhe = %s, atualizado_em = now()
                    WHERE id = %s AND pedido_id = %s AND estado = 'pedido'
                      AND pedido_id IN (SELECT id FROM conc_robo_pedido WHERE status = 'rodando')""",
                (estado, str(motivo or '')[:400] or None,
                 json.dumps(detalhe, ensure_ascii=False) if detalhe is not None else None, int(item_id), int(pedido_id)))
    return cur.rowcount > 0


def robo_concluir(cur, pid, status, resultado=None, resumo=None, saida=None):
    """O robô devolve o fim do pedido. → False se o pedido não estava rodando (expirado, por exemplo)."""
    if status not in ROBO_FIM:
        raise ValueError('Status inválido.')
    if resumo is not None and not isinstance(resumo, dict):
        raise ValueError('Resumo inválido.')
    cur.execute("""UPDATE conc_robo_pedido SET status = %s, fim_em = now(), resultado = %s, resumo = %s, saida = %s
                    WHERE id = %s AND status = 'rodando' RETURNING tipo, simular""",
                (status, str(resultado or '')[:400] or None,
                 json.dumps(resumo, ensure_ascii=False) if resumo is not None else None,
                 str(saida or '')[-200000:] or None, int(pid)))
    r = cur.fetchone()
    if not r:
        return False
    # simulação pedida na tela OU gravar desligado no servidor (CONC_476_EFETIVAR): o robô diz no resumo
    simulado = bool(r[1] or (resumo or {}).get('simulado'))
    if simulado:
        motivo = 'simulação: o robô conferiu no SSW e não gravou — pronta para rodar de verdade'
    else:
        motivo = 'o robô parou antes de chegar nesta' if status != 'ok' else 'o robô não chegou nesta'
    _robo_devolver(cur, [int(pid)], motivo)
    # na simulação o robô conta, despesa a despesa, o que viu e o que faria (resumo.itens = {id: texto})
    for iid, txt in ((resumo or {}).get('itens') or {}).items() if simulado else ():
        if str(iid).isdigit():
            cur.execute("""UPDATE conc_robo_item SET motivo = %s WHERE id = %s AND estado = 'marcado'""",
                        (('simulação: ' + str(txt))[:400], int(iid)))
    return r[0]


def robo_estado(cur, n=6):
    """Para a tela: os últimos pedidos, quando o servidor perguntou pela última vez e o que está marcado/no robô."""
    _robo_limpar(cur)
    iso = iso_brt
    cur.execute("""SELECT id, tipo, pedido_por, pedido_em, status, iniciado_em, fim_em, resultado, resumo, simular,
                          bi_status, bi_pedido_em, bi_fim_em, bi_msg, bi_alvos
                     FROM conc_robo_pedido ORDER BY id DESC LIMIT %s""", (n,))
    pedidos = [{'id': r[0], 'tipo': r[1], 'por': r[2], 'em': iso(r[3]), 'status': r[4], 'iniciado_em': iso(r[5]),
                'fim_em': iso(r[6]), 'resultado': r[7], 'resumo': r[8], 'simular': bool(r[9]),
                'bi_status': r[10], 'bi_pedido_em': iso(r[11]), 'bi_fim_em': iso(r[12]), 'bi_msg': r[13], 'bi_alvos': r[14]}
               for r in cur.fetchall()]
    cur.execute("SELECT visto_em, maquina FROM conc_robo_visto WHERE id = 1")
    v = cur.fetchone()
    # na fila agora + o resultado do último pedido de despesas (o que a pessoa quer ver depois de rodar)
    cur.execute("SELECT max(id) FROM conc_robo_pedido WHERE tipo = 'fila' AND status NOT IN ('fila', 'rodando')")
    ult = cur.fetchone()[0]
    cur.execute(f"""SELECT {_COLS_ITEM} FROM conc_robo_item
                     WHERE estado IN ('marcado', 'pedido') OR (pedido_id = %s AND estado IN ('feito', 'ja_estava', 'parou'))
                     ORDER BY CASE acao WHEN 'estornar' THEN 0 ELSE 1 END, conta, data_banco, id""", (ult or 0,))
    itens = [_item_robo(x) for x in cur.fetchall()]
    return {'pedidos': pedidos, 'visto_em': iso(v[0]) if v else None, 'maquina': v[1] if v else None,
            'itens': itens, 'ultimo_pedido_fila': ult}


def robo_itens_das_linhas(cur, conta, banco_ids, refs_sobra=()):
    """O último item de cada (ação, despesa) das linhas do banco na tela — para a caixinha e o resultado na linha.
    refs_sobra: os estornos pedidos pelas linhas "Só no SSW" (sem linha do banco)."""
    if not banco_ids and not refs_sobra:
        return []
    cur.execute(f"""SELECT DISTINCT ON (acao, ref) {_COLS_ITEM} FROM conc_robo_item
                     WHERE conta = %s AND estado <> 'cancelado'
                       AND (banco && %s::text[] OR (acao = 'estornar' AND ref = ANY(%s) AND banco = '{{}}'))
                     ORDER BY acao, ref, id DESC""", (conta, list(banco_ids), list(refs_sobra)))
    return [_item_robo(x) for x in cur.fetchall()]


def robo_saida(cur, pid):
    cur.execute("SELECT saida FROM conc_robo_pedido WHERE id = %s", (int(pid),))
    r = cur.fetchone()
    return r[0] if r else None


def _com_cursor(get_db, fn):
    conn = get_db()
    try:
        _garantir(conn)
        with conn.cursor() as cur:
            r = fn(cur)
        conn.commit()
        return r
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# ── 477: o painel pede a atualização do DRE no Power BI (14/12/2026) ─────────
# O servidor da empresa recarrega o 477 no banco; quem pede ao Power BI é o PAINEL, com a mesma credencial
# que já lê o BI (o app do Azure é membro do workspace — testado em 14/12: o DRE atualizou em ~1 min 20 s).
# Workspace Pro: a Microsoft conta até 8 atualizações por dia pela API, as agendadas juntas (o botão
# "Atualizar agora" do site não entra). Se o Power BI recusar, o 477 do banco já está novo e a tela avisa.
BI_ESPERA_MAX_MIN = 30
BI_LIMITE_DIA = 8
BI_DA_CARGA = {'477': 'dre', '456': 'contabil'}          # que modelo lê cada carga
BI_ROTULO = {'dre': 'DRE (477)', 'contabil': 'contábil (456)'}
_BI_HIST = {}                                            # modelo -> (quando leu, lista)


def _pbi_url(pbi, alvo):
    return f"https://api.powerbi.com/v1.0/myorg/groups/{pbi['group']}/datasets/{pbi[alvo]}/refreshes"


def _pbi_ok(pbi, alvo):
    return bool(pbi and pbi.get('group') and pbi.get(alvo))


def bi_pedir_refresh(pbi, alvo='dre'):
    """Pede a atualização de um modelo → (True, None) ou (False, explicação)."""
    if not _pbi_ok(pbi, alvo):
        return False, 'Power BI não configurado no painel'
    import requests
    try:
        r = requests.post(_pbi_url(pbi, alvo), headers={'Authorization': f"Bearer {pbi['token']()}"},
                          json={'notifyOption': 'NoNotification'}, timeout=30)
    except Exception as e:
        return False, f'não consegui falar com o Power BI ({type(e).__name__})'
    _BI_HIST.pop(alvo, None)
    if r.status_code == 202:
        return True, None
    txt = (r.text or '')[:300]
    if r.status_code == 400 and 'already' in txt.lower():
        return True, None                                # já há uma atualização em andamento: acompanha essa
    if r.status_code == 429 or 'limit' in txt.lower():
        return False, 'limite de atualizações do dia — o banco já está novo, o BI pega na próxima agendada'
    return False, f'o Power BI respondeu {r.status_code}: {txt}'


def bi_historico(pbi, alvo='dre', cache_s=20):
    """As últimas atualizações do modelo (lista da API) ou None se não deu para ler. Cache curto: a tela pergunta a cada 15 s."""
    if not _pbi_ok(pbi, alvo):
        return None
    em, v = _BI_HIST.get(alvo, (0.0, None))
    if v is not None and time.time() - em < cache_s:
        return v
    import requests
    try:
        r = requests.get(_pbi_url(pbi, alvo) + '?$top=30', headers={'Authorization': f"Bearer {pbi['token']()}"}, timeout=30)
        r.raise_for_status()
        v = r.json().get('value') or []
    except Exception:
        return None
    _BI_HIST[alvo] = (time.time(), v)
    return v


def _utc(s):
    """'2026-12-14T13:37:05.123Z' → datetime com fuso (UTC)."""
    try:
        return datetime.fromisoformat(str(s)[:19]).replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def bi_hoje(hist, agora=None):
    """Quantas atualizações do DRE começaram hoje (dia de Brasília), agendadas e pela API."""
    if hist is None:
        return None
    agora = agora or datetime.now(timezone.utc)
    hoje = (agora - timedelta(hours=3)).date()
    return sum(1 for h in hist if _utc(h.get('startTime')) and (_utc(h['startTime']) - timedelta(hours=3)).date() == hoje)


def _bi_situacao(hist, pedido_em, agora):
    """Como está a atualização pedida → ('rodando' | 'ok' | 'erro', mensagem, fim). Qualquer uma que começou depois do
    pedido e terminou serve (até a agendada, se cair junto)."""
    if hist is not None:
        desde = pedido_em - timedelta(seconds=90)
        meus = [h for h in hist if _utc(h.get('startTime')) and _utc(h['startTime']) >= desde]
        ok = [h for h in meus if h.get('status') == 'Completed']
        rodando = [h for h in meus if h.get('status') == 'Unknown' and not h.get('endTime')]
        falhou = [h for h in meus if h.get('status') in ('Failed', 'Cancelled', 'Disabled')]
        if ok:
            return 'ok', None, _utc(ok[0].get('endTime')) or agora
        if falhou and not rodando:
            return 'erro', f"falhou: {str(falhou[0].get('serviceExceptionJson') or falhou[0].get('status'))[:200]}", agora
    if agora - pedido_em > timedelta(minutes=BI_ESPERA_MAX_MIN):
        return 'erro', f'não terminou em {BI_ESPERA_MAX_MIN} min', agora
    return 'rodando', None, None


def bi_acompanhar(cur, ler_hist, agora=None):
    """Fecha as atualizações do BI do último pedido. ler_hist(modelo) → histórico. → True quando algum modelo acabou de
    concluir (a tela relê o BI). O pedido só sai de 'rodando' quando todos os modelos terminam."""
    cur.execute("""SELECT id, bi_pedido_em, bi_alvos, bi_msg FROM conc_robo_pedido
                    WHERE tipo = '477' AND bi_status = 'rodando' ORDER BY id DESC LIMIT 1""")
    r = cur.fetchone()
    if not r:
        return False
    pid, pedido_em, alvos, msg = r
    agora = agora or datetime.now(timezone.utc)
    alvos, msgs, fim, novo = dict(alvos or {'dre': 'rodando'}), [msg] if msg else [], None, False
    for alvo in [a for a, st in alvos.items() if st == 'rodando']:
        st, m, f = _bi_situacao(ler_hist(alvo), pedido_em, agora)
        alvos[alvo] = st
        novo = novo or st == 'ok'
        fim = max(x for x in (fim, f) if x) if (fim or f) else None
        if m:
            msgs.append(f'{BI_ROTULO.get(alvo, alvo)}: {m}')
    geral = 'rodando' if 'rodando' in alvos.values() else 'erro' if 'erro' in alvos.values() else 'ok'
    cur.execute("""UPDATE conc_robo_pedido SET bi_status = %s, bi_alvos = %s, bi_msg = %s,
                          bi_fim_em = CASE WHEN %s = 'rodando' THEN NULL ELSE COALESCE(%s, now()) END WHERE id = %s""",
                (geral, json.dumps(alvos), ' · '.join(msgs)[:500] or None, geral, fim, pid))
    return novo


def bi_marcar_pedido(cur, pid, pedidos):
    """pedidos = {modelo: (aceito, mensagem)} do que o painel acabou de pedir."""
    alvos = {a: 'rodando' if ok else 'erro' for a, (ok, _) in pedidos.items()}
    msg = ' · '.join(f'{BI_ROTULO.get(a, a)}: {m}' for a, (ok, m) in pedidos.items() if m)
    vivo = 'rodando' in alvos.values()
    cur.execute("""UPDATE conc_robo_pedido SET bi_status = %s, bi_alvos = %s, bi_pedido_em = now(), bi_msg = %s,
                          bi_fim_em = CASE WHEN %s THEN NULL ELSE now() END WHERE id = %s""",
                ('rodando' if vivo else 'erro', json.dumps(alvos), msg[:500] or None, vivo, int(pid)))


def cargas_ok(status, resumo):
    """Que cargas entraram no banco. Servidor com a versão antiga (só 477) não manda 'cargas'."""
    cargas = (resumo or {}).get('cargas') if isinstance(resumo, dict) else None
    if isinstance(cargas, dict):
        return [k for k in BI_DA_CARGA if cargas.get(k) == 'ok']
    return ['477'] if status == 'ok' else []


# ── Power BI (456 no dataset contábil, 477 no DRE) ───────────────────────────

T456 = "'public extrato_bancario_456'"
T477 = "'public consulta_despesas_477'"
_COLS_456 = ['nlanca', 'orig', 'data', 'documento', 'cnpj', 'cliente_fornecedor', 'historico', 'valor',
             'sit', 'saldo', 'ordem', 'transferencia_interna', 'ref_477_uni', 'ref_477_numlancto',
             'ref_477_parcela']
_COLS_PEND = ['uni', 'numlancto', 'parcela', 'evento', 'nome_fornecedor', 'cnpj_fornecedor', 'nome_favorecido',
              'cnpj_favorecido', 'historico_despesa', 'vlr_final', 'data_pgto', 'vencimen', 'aprovacao', 'arq', 'arq_remessa']
_COLS_LIQ = ['uni', 'numlancto', 'parcela', 'evento', 'descr_evento', 'nome_fornecedor', 'cnpj_fornecedor',
             'nome_favorecido', 'cnpj_favorecido', 'historico_despesa', 'vlr_final', 'liq_valor',
             'liq_ban', 'liq_agen', 'liq_ctacorrent', 'liq_data_extrato', 'liq_formaliquid']


def remessa_presa(r):
    """Arquivo da remessa em que a despesa PENDENTE está presa, ou None. 477, "Situação no arquivo C Pagar": B =
    enviada ao banco, L = o retorno voltou e liquidou. Com B a 476 nem mostra a parcela, até alguém tirar no 475."""
    if str(r.get('arq') or '').strip().upper() != 'B':
        return None
    return str(r.get('arq_remessa') or '').strip() or 'enviada ao banco'


# Eventos que o SSW liquida sem aprovação. Dos demais, a 476 responde "Não Aprovado" (17/12/2026, 7 recusadas). O
# cadastro de eventos (479) não diz quais são; saiu das baixas de set a dez/2026 que não foram em dinheiro:
# 5101 e 5102 frete de agregado e de terceiro, 5228 diárias, 5312 juros, 5317 tarifa bancária, 5403 pedágio.
EVENTOS_SEM_APROVACAO = {'5101', '5102', '5228', '5312', '5317', '5403'}


def falta_aprovar(r):
    """A despesa PENDENTE do 477 ainda precisa de aprovação para a 476 deixar baixar?"""
    return not str(r.get('aprovacao') or '').strip() and str(r.get('evento') or '').strip() not in EVENTOS_SEM_APROVACAO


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
    cob = dax456(f'EVALUATE ROW("ate", CALCULATE(MAX({T456}[periodo_fim]), FILTER({T456}, {f})), '
                 f'"foto", CALCULATE(MAX({T456}[data_importacao]), FILTER({T456}, {f})))')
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

    componentes, outras, modelos = {}, [], {}
    lotes = [s for s in ssw if _eh_lote(s)]       # a janela inteira: de 31/12 ao próximo dia útil passam de 3 dias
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
        if dia and (cr not in modelos or dia > modelos[cr][0]):
            modelos[cr] = (dia, f'{k[0]}-{k[1]}-{k[2]}')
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
            'remessa': remessa_presa(r), 'falta_aprovar': falta_aprovar(r),
        })
    foto = dax477(f'EVALUATE ROW("foto", MAX({T477}[data_importacao]))')
    foto_477 = (foto[0].get('foto') if foto else None)
    return {'ssw': ssw, 'cobertura': cobertura, 'componentes': componentes, 'pendentes': pendentes, 'outras': outras,
            'foto_477': str(foto_477)[:16] if foto_477 else None,
            'foto_456': str(cob[0].get('foto') or cob[0].get('[foto]') or '')[:16] or None if cob else None,
            'modelos': {c: ref for c, (_, ref) in modelos.items()}}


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


def iso_brt(v):
    """Data/hora em texto, na hora de Brasília. O servidor do painel roda em UTC e o Postgres devolve a hora dele: a
    tela mostrava 3 horas a mais (17/12/2026). Sem fuso (data pura, carga do 477/456) fica como está."""
    if v is None:
        return None
    if isinstance(v, datetime) and v.tzinfo is not None:
        v = v.astimezone(BRT)
    return v.isoformat()


def _json(v):
    if isinstance(v, (date, datetime)):
        return iso_brt(v)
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
                    [dict(p) for p in bi.get('pendentes') or []], outras, pares_aprendidos(get_db),
                    baixadas_valem=bool(bi.get('foto_456') and bi.get('foto_477') and bi['foto_456'] > bi['foto_477']),
                    dias_movimento=dias_com_movimento(get_db, conta, de, ate))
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
    ids_b = [l['id'] for l in res['banco']]
    ids_s = list(usados | {x['id'] for x in res['sobras']})
    robo_itens, notas, sugestoes = _com_cursor(get_db, lambda cur: (
        robo_itens_das_linhas(cur, conta, ids_b, [r for r in map(ref_estorno_sobra, res['sobras']) if r]), notas_das_linhas(cur, conta, ids_b, ids_s), notas_sugestoes(cur)))
    return _json({
        'robo_itens': robo_itens, 'notas': notas, 'notas_sugestoes': sugestoes,
        'ok': True, 'conta': conta, 'apelido': apelido, 'de': de, 'ate': ate,
        'cobertura_456': bi['cobertura'], 'foto_477': bi.get('foto_477'), 'foto_456': bi.get('foto_456'),
        'modelo_conta': (bi.get('modelos') or {}).get(conta),
        'banco': res['banco'], 'sobras': res['sobras'], 'kpis': kpis(res),
        'ssw_por_id': {i: todos[i] for i in usados if i in todos},
        'candidatos': sorted(candidatos, key=lambda s: (s['data'], s.get('ordem') or 0)),
        'saldo': {'dia': ult, 'banco': saldo_b, 'ssw': saldo_ssw(bi['ssw'], ult) if ult else None},
        'arquivos': arqs, 'motivos_banco': MOTIVOS_BANCO, 'motivos_ssw': MOTIVOS_SSW,
        'dias_banco': sorted(dias_banco),
    })


# ── rotas ────────────────────────────────────────────────────────────────────

def registrar(app, page_required, dax456, dax477, get_db, pbi=None):
    """pbi = {'token': função que devolve o token, 'group': workspace, 'dre': modelo do 477, 'contabil': modelo do 456}
    — para pedir a atualização do BI depois da carga (sem ele, o 477 recarrega no banco e a tela avisa que o BI não foi pedido)."""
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
        r = {'ok': True, 'id': novo}
        de, ate = _dia(b.get('de')), _dia(b.get('ate'))
        if b.get('acao') == 'vincular' and b.get('robo') is True and de and ate:
            # a confirmação já está gravada: se a marcação falhar, a tela avisa e a pessoa marca à mão
            conta = str(b.get('conta') or '').strip()
            try:
                r['robo'], r['robo_aviso'] = robo_marcar_confirmada(
                    get_db, montar(get_db, dax456, dax477, conta, de, ate), conta, str(b['banco'][0]), _quem())
            except Exception as e:
                r['robo'], r['robo_aviso'] = False, str(e)
        return jsonify(r)

    @app.route('/api/conciliacao/nota', methods=['POST'])
    @page_required('conciliacao')
    def api_conciliacao_nota():
        b = request.get_json(silent=True) or {}
        ids = lambda k: [str(x) for x in (b.get(k) or [])][:200]

        def fn(cur):
            erro = gravar_nota(cur, b, _quem())
            if erro:
                return erro, None, None
            # devolve as anotações da linha, e a tela troca só elas (sem reler o BI nem sair do lugar)
            return None, notas_das_linhas(cur, str(b['conta']).strip(), ids('banco_ids'), ids('ssw_ids')), notas_sugestoes(cur)
        erro, notas, sug = _com_cursor(get_db, fn)
        if erro:
            return jsonify({'ok': False, 'error': erro}), 400
        return jsonify(_json({'ok': True, 'notas': notas, 'notas_sugestoes': sug}))

    # ── robô do SLTBL-10: a tela marca e pede ──
    @app.route('/api/conciliacao/robo')
    @page_required('conciliacao')
    def api_conciliacao_robo():
        try:
            return jsonify(_json({'ok': True, **_estado()}))
        except Exception as e:
            return jsonify({'ok': False, 'error': str(e)}), 500

    def _estado():
        """Estado do robô para a tela + a atualização do BI do último 477 (e quantas o DRE já teve hoje)."""
        hist = bi_historico(pbi) if pbi else None

        def fn(cur):
            if bi_acompanhar(cur, lambda alvo: hist if alvo == 'dre' else bi_historico(pbi, alvo)):
                with _TRAVA:
                    _CACHE.clear()          # o DRE terminou: a próxima tela relê o 477 novo
            e = robo_estado(cur)
            e['bi'] = {'hoje': bi_hoje(hist), 'limite': BI_LIMITE_DIA}
            return e
        return _com_cursor(get_db, fn)

    @app.route('/api/conciliacao/robo/marcar', methods=['POST'])
    @page_required('conciliacao')
    def api_conciliacao_robo_marcar():
        b = request.get_json(silent=True) or {}
        conta, acao, banco_id = str(b.get('conta') or '').strip(), b.get('acao'), str(b.get('banco') or '')
        ssw_id = str(b.get('ssw') or '')
        if ssw_id and acao == 'estornar' and b.get('marcar') is not False and conta.count('/') == 2:
            # linha "Só no SSW" (21/12/2026): a baixa está aqui e o dinheiro não saiu desta conta
            de, ate = _dia(b.get('de')), _dia(b.get('ate'))
            if not de or not ate:
                return jsonify({'ok': False, 'error': 'período inválido'}), 400
            erro, itens = itens_para_estornar_sobra(montar(get_db, dax456, dax477, conta, de, ate), conta, ssw_id)
            if not erro:
                erro = _com_cursor(get_db, lambda cur: robo_marcar(cur, conta, 'estornar', itens, _quem()))
            if erro:
                return jsonify({'ok': False, 'error': erro}), 400
            return jsonify(_json({'ok': True, **_estado()}))
        if conta.count('/') != 2 or not banco_id or acao not in ('baixar', 'estornar'):
            return jsonify({'ok': False, 'error': 'pedido incompleto'}), 400
        if b.get('marcar') is False:
            erro = _com_cursor(get_db, lambda cur: robo_desmarcar(cur, conta, banco_id, acao, quem=_quem()))
        else:
            de, ate = _dia(b.get('de')), _dia(b.get('ate'))
            if not de or not ate:
                return jsonify({'ok': False, 'error': 'período inválido'}), 400
            # a linha é conferida no que a tela mostra agora (mesma conta, período e foto do BI)
            erro, itens = itens_para_marcar(montar(get_db, dax456, dax477, conta, de, ate), conta, banco_id, acao,
                                            ja_tirou=b.get('ja_tirou') is True, ja_aprovou=b.get('ja_aprovou') is True)
            if not erro:
                erro = _com_cursor(get_db, lambda cur: robo_marcar(cur, conta, acao, itens, _quem()))
        if erro:
            return jsonify({'ok': False, 'error': erro}), 400
        return jsonify(_json({'ok': True, **_estado()}))

    @app.route('/api/conciliacao/robo/tirar', methods=['POST'])
    @page_required('conciliacao')
    def api_conciliacao_robo_tirar():
        b = request.get_json(silent=True) or {}
        erro = _com_cursor(get_db, lambda cur: robo_desmarcar(cur, None, item_id=int(b.get('id') or 0), quem=_quem()))
        if erro:
            return jsonify({'ok': False, 'error': erro}), 400
        return jsonify(_json({'ok': True, **_estado()}))

    @app.route('/api/conciliacao/robo/pedir', methods=['POST'])
    @page_required('conciliacao')
    def api_conciliacao_robo_pedir():
        b = request.get_json(silent=True) or {}
        try:
            pid = _com_cursor(get_db, lambda cur: robo_pedir(
                cur, b.get('tipo'), _quem(), b.get('simular') is True, str(b.get('conta') or ''),
                _dia(b.get('de'), None), _dia(b.get('ate'), None)))
        except ValueError as e:
            return jsonify({'ok': False, 'error': str(e)}), 400
        return jsonify(_json({'ok': True, 'id': pid, **_estado()}))

    @app.route('/api/conciliacao/robo/<int:pid>/saida')
    @page_required('conciliacao')
    def api_conciliacao_robo_saida(pid):
        return jsonify({'ok': True, 'saida': _com_cursor(get_db, lambda cur: robo_saida(cur, pid)) or ''})

    # ── robô do SLTBL-10: o servidor da empresa pergunta e devolve (sem sessão; cabeçalho X-Robo-Chave) ──
    def _robo_negado():
        if not (os.getenv('CONC_ROBO_CHAVE') or os.getenv('COMPROV_ROBO_CHAVE')):
            return jsonify({'ok': False, 'error': 'Robô da conciliação não configurado (CONC_ROBO_CHAVE).'}), 503
        if not chave_robo_ok(request.headers.get('X-Robo-Chave')):
            return jsonify({'ok': False, 'error': 'Chave do robô inválida.'}), 403
        return None

    @app.route('/api/conciliacao/servidor/pedido')
    def api_conciliacao_servidor_pedido():
        neg = _robo_negado()
        if neg:
            return neg
        tipos = [t for t in (request.args.get('tipos') or ','.join(ROBO_TIPOS)).split(',') if t in ROBO_TIPOS]
        maq = (request.headers.get('X-Maquina') or '')[:60]
        return jsonify(_json({'ok': True, 'pedido': _com_cursor(get_db, lambda cur: robo_proximo(cur, maq, tipos))}))

    @app.route('/api/conciliacao/servidor/item', methods=['POST'])
    def api_conciliacao_servidor_item():
        neg = _robo_negado()
        if neg:
            return neg
        d = request.get_json(silent=True)
        if not isinstance(d, dict) or not isinstance(d.get('pedido'), int) or not isinstance(d.get('item'), int):
            return jsonify({'ok': False, 'error': 'JSON inválido.'}), 400
        try:
            ok = _com_cursor(get_db, lambda cur: robo_item(cur, d['pedido'], d['item'], d.get('estado'),
                                                           d.get('motivo'), d.get('detalhe')))
        except ValueError as e:
            return jsonify({'ok': False, 'error': str(e)}), 400
        return jsonify({'ok': True, 'gravado': ok})

    @app.route('/api/conciliacao/servidor/resultado', methods=['POST'])
    def api_conciliacao_servidor_resultado():
        neg = _robo_negado()
        if neg:
            return neg
        if not request.content_length or request.content_length > 2 * 1024 * 1024:
            return jsonify({'ok': False, 'error': 'Resultado sem tamanho ou grande demais.'}), 413
        d = request.get_json(silent=True)
        if not isinstance(d, dict) or not isinstance(d.get('id'), int):
            return jsonify({'ok': False, 'error': 'JSON inválido.'}), 400
        try:
            tipo = _com_cursor(get_db, lambda cur: robo_concluir(cur, d['id'], d.get('status'), d.get('resultado'),
                                                                 d.get('resumo'), d.get('saida')))
        except ValueError as e:
            return jsonify({'ok': False, 'error': str(e)}), 400
        if tipo == '477':
            # o que entrou no banco (477 → DRE, 456 → contábil) o painel pede ao Power BI; a tela acompanha
            pedidos = {BI_DA_CARGA[k]: bi_pedir_refresh(pbi, BI_DA_CARGA[k]) for k in cargas_ok(d.get('status'), d.get('resumo'))}
            if pedidos:
                _com_cursor(get_db, lambda cur: bi_marcar_pedido(cur, d['id'], pedidos))
        if tipo:
            # despesas baixadas/estornadas: a próxima tela relê o BI
            with _TRAVA:
                _CACHE.clear()
        return jsonify({'ok': True, 'gravado': bool(tipo)})
