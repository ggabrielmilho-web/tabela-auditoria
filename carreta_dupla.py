# -*- coding: utf-8 -*-
"""CARRETA EM DOIS MANIFESTOS — alerta no WhatsApp (22/12/2026).

O PEDIDO. O SSW trava o CAVALO em dois manifestos (o MDF-e dá multa), mas não a CARRETA (semi-reboque não
é veículo automotor). Em nov–dez/26 a TZC0I41 saiu em manifestos que se sobrepõem, cada um com um cavalo
(Marcelo × Bruno, Marcelo × João): placa digitada errada na escala. O Luiz (operacional) pediu o alerta e
fica com a validação de cada caso — "pode acontecer, em viagens perto".

A REGRA (decisão do Gabriel com o Luiz, 22/12/2026) — só documento, nada de GPS (carreta muda não pode
calar o alerta):
    a MESMA carreta (carreta 1 ou 2, as duas grafias da placa) em dois manifestos com as SAÍDAS a até
    24 h uma da outra, MENOS quando
      * um dos dois está CANCELADO no SSW (80 dos 129 pares de 25/10–22/12 eram cancelamento/reemissão), ou
      * o 1º já tinha CHEGADA (encerrado) antes de o 2º sair (35 dos 129).
      * os dois manifestos têm o MESMO cavalo (23/12/2026: o Luiz recebeu um par de mesmo cavalo e lembrou
        que o combinado era só a carreta — cavalo igual é manifesto da mesma viagem ou local, não placa errada).
    Simulado em 25/10–22/12 (1.232 manifestos): 5 alertas em 8,3 semanas (inclui os dois pares de 24 h do
    print do Luiz).

DE ONDE VEM. O relatório 200 do SSW (`'public manifestos_200'`, mesma rodada do 916), que traz saída,
chegada, situação (CHEGOU / EM TRANSITO / CANCELADO) e as duas carretas. Horários do SSW = Brasília.

QUANDO AVISA. Roda depois de cada refresh do BI (+ ESPERA_MIN). Um par só vai para o WhatsApp na rodada
SEGUINTE à que o viu, se continuar valendo — o manifesto cancelado minutos depois do erro não dispara.
Cada par é avisado UMA vez (`carreta_dupla_alertas.avisado_em`). Fora de CARRETA_DUPLA_HORARIO o aviso
espera a próxima rodada dentro do horário. Só par cujo 2º manifesto saiu nas últimas RECENTE_H horas.

CHAVES (nascem desligadas):
    CARRETA_DUPLA=true            liga a conferência (só lê o BI e grava a própria tabela)
    CARRETA_DUPLA_ENVIO=true      manda o WhatsApp (UAZAPI_URL / UAZAPI_TOKEN, as mesmas do PGR e do CIOT)
    CARRETA_DUPLA_UAZAPI_TO       destinatário(s), separados por vírgula
    CARRETA_DUPLA_JANELA_H        24
    CARRETA_DUPLA_HORARIO         06:00-22:00 (Brasília)

Linha de comando (lê o BI, não grava nem envia):
    python -X utf8 carreta_dupla.py --dry-run [--dias 7]     os pares e a mensagem que sairia
"""
import logging
import os
import re
import sys
import time
from datetime import datetime, timedelta

import requests

import placas as pl

_logger = logging.getLogger('carreta_dupla')

T = "'public manifestos_200'"

JANELA_H = float(os.getenv('CARRETA_DUPLA_JANELA_H', '24'))
LER_DIAS = 4                 # emissão lida para trás: cobre o par de 24 h + folga de refresh atrasado
RECENTE_H = 48               # só avisa par cujo 2º manifesto saiu há até isto
ESPERA_MIN = int(os.getenv('CARRETA_DUPLA_ESPERA_MIN', '10'))   # depois do fim do refresh
POLL_MIN = 5
MAX_PARES_MSG = 10

UAZAPI_URL = (os.getenv('UAZAPI_URL', '') or '').rstrip('/')
UAZAPI_TOKEN = os.getenv('UAZAPI_TOKEN', '') or ''
DESTINATARIOS = os.getenv('CARRETA_DUPLA_UAZAPI_TO', '') or ''
ENVIO_ATIVO = os.getenv('CARRETA_DUPLA_ENVIO', 'false').strip().lower() == 'true'
HORARIO = os.getenv('CARRETA_DUPLA_HORARIO', '06:00-22:00')
INTERVALO_ENVIO_SEG = 60


def ligado():
    return os.getenv('CARRETA_DUPLA', 'false').strip().lower() == 'true'


# ── Leitura ──────────────────────────────────────────────────────────────────

def consulta(desde):
    d = f'DATE({desde.year},{desde.month},{desde.day})'
    cols = {'m': 'num_manif', 'e': 'emissao', 'sd': 'saida_data', 'sh': 'saida_hora', 'cd': 'chegada_data',
            'ch': 'chegada_hora', 'cav': 'placa_cavalo', 'car': 'placa_carreta', 'car2': 'placa_carreta2',
            'mot': 'motorista', 'orig': 'cidade_uf_origem', 'dest': 'cidade_uf_dest', 'sit': 'situacao_manifesto'}
    sel = ', '.join(f'"{k}", {T}[{v}]' for k, v in cols.items())
    return f"EVALUATE SELECTCOLUMNS(FILTER({T}, {T}[emissao] >= {d}), {sel})"


def _dt(v):
    if v in (None, ''):
        return None
    if isinstance(v, datetime):
        return v
    try:
        return datetime.fromisoformat(str(v)[:19])
    except ValueError:
        return None


def _junta(d, h):
    """saida_data (dia) + saida_hora (hora num 30/12/1899) → datetime de Brasília."""
    dia, hora = _dt(d), _dt(h)
    if dia is None:
        return None
    return dia.replace(hour=hora.hour, minute=hora.minute, second=0) if hora else dia


def _norm(s):
    return re.sub(r'[^A-Za-z0-9]', '', str(s or '')).upper()


def manifestos(linhas):
    """As linhas do 200 → manifestos com saída/chegada em datetime. Repetido fica o último."""
    out = {}
    for r in linhas or []:
        k = _norm(r.get('m'))
        if not k:
            continue
        saida = _junta(r.get('sd'), r.get('sh')) or _dt(r.get('e'))
        if saida is None:
            continue
        out[k] = {'manifesto': str(r.get('m') or '').strip(), 'saida': saida,
                  'chegada': _junta(r.get('cd'), r.get('ch')),
                  'cavalo': str(r.get('cav') or '').strip().upper(),
                  'carretas': [str(x).strip().upper() for x in (r.get('car'), r.get('car2')) if x and str(x).strip()],
                  'motorista': str(r.get('mot') or '').strip(),
                  'origem': str(r.get('orig') or '').strip(), 'destino': str(r.get('dest') or '').strip(),
                  'situacao': str(r.get('sit') or '').strip().upper()}
    return list(out.values())


# ── A regra (pura) ───────────────────────────────────────────────────────────

def detectar(mans, janela_h=JANELA_H):
    """Pares (1º, 2º) da mesma carreta com as saídas a até `janela_h` horas, fora cancelado e fora o 1º
    que já tinha chegado quando o 2º saiu. Puro (testável)."""
    por = {}
    for m in mans:
        if m['situacao'] == 'CANCELADO':
            continue
        for chave in {pl.mercosul(c) for c in m['carretas']}:
            por.setdefault(chave, []).append(m)
    pares = []
    for chave, lst in por.items():
        lst.sort(key=lambda m: (m['saida'], m['manifesto']))
        for i, b in enumerate(lst):
            for a in lst[:i]:
                if a['manifesto'] == b['manifesto']:
                    continue
                horas = (b['saida'] - a['saida']).total_seconds() / 3600
                if horas > janela_h:
                    continue
                if a['chegada'] is not None and a['chegada'] <= b['saida']:
                    continue
                if pl.mercosul(a['cavalo']) == pl.mercosul(b['cavalo']):
                    continue                       # mesmo cavalo: não é placa de carreta errada (Luiz, 23/12)
                carreta = next((c for c in b['carretas'] if pl.mercosul(c) == chave), chave)
                pares.append({'chave': f"{_norm(a['manifesto'])}|{_norm(b['manifesto'])}|{chave}",
                              'carreta': carreta, 'a': a, 'b': b, 'horas': horas,
                              'mesmo_cavalo': False})
    pares.sort(key=lambda p: p['b']['saida'])
    return pares


# ── Mensagem ─────────────────────────────────────────────────────────────────

def _f(t):
    return t.strftime('%d/%m %H:%M') if t else '—'


def _cidade(s):
    """'POUSO ALEGRE/MG' (como vem no 200) → 'Pouso Alegre/MG'."""
    if not s:
        return '—'
    cidade, _, uf = s.rpartition('/')
    return f'{cidade.title()}/{uf.upper()}' if cidade else s.title()


def _linha_manifesto(n, m, chave, outro_saida=None):
    """Cavalo e carreta por extenso: a placa do cavalo muda entre os dois manifestos e, sem o rótulo, parecia
    que era a carreta que não batia (Gabriel, 23/12). A carreta sai como está NESTE manifesto (a grafia pode
    ser a antiga num e a Mercosul no outro)."""
    carreta = next((c for c in m['carretas'] if pl.mercosul(c) == chave), chave)
    txt = (f"{n}º {m['manifesto']} · saída {_f(m['saida'])}\n"
           f"   Carreta {carreta} · Cavalo {m['cavalo'] or '—'}\n"
           f"   {m['motorista'] or '—'}\n"
           f"   {_cidade(m['origem'])} → {_cidade(m['destino'])}")
    if outro_saida is not None:
        if m['chegada'] is None:
            txt += '\n   sem chegada no SSW'
        else:
            txt += f"\n   chegada {_f(m['chegada'])} (depois da saída do 2º)"
    return txt


def texto_par(p):
    chave = p['chave'].rsplit('|', 1)[1]
    cab = f"*Carreta {p['carreta']}* · {p['horas']:.0f} h entre as saídas"
    return '\n'.join([cab, _linha_manifesto(1, p['a'], chave, p['b']['saida']), _linha_manifesto(2, p['b'], chave)])


def mensagem_de(textos):
    """A mensagem do WhatsApp a partir dos textos de cada par (`texto_par`, guardado na tabela)."""
    n = len(textos)
    cab = (f"🚛 *Carreta em dois manifestos* — {n} caso{'s' if n > 1 else ''}\n"
           f"Mesma carreta com cavalos diferentes em manifestos com até {JANELA_H:.0f} h de diferença, "
           "sem cancelamento e sem chegada do 1º. "
           "Confira se a placa está certa.")
    corpo = list(textos[:MAX_PARES_MSG])
    if n > MAX_PARES_MSG:
        corpo.append(f'… e mais {n - MAX_PARES_MSG}.')
    return cab + '\n\n' + '\n\n'.join(corpo)


def mensagem(pares):
    return mensagem_de([texto_par(p) for p in pares])


# ── Banco ────────────────────────────────────────────────────────────────────

DDL = """
CREATE TABLE IF NOT EXISTS carreta_dupla_alertas (
    chave           VARCHAR(80) PRIMARY KEY,   -- manifesto1|manifesto2|carreta
    carreta         VARCHAR(10) NOT NULL,
    manifesto_1     VARCHAR(20) NOT NULL,
    manifesto_2     VARCHAR(20) NOT NULL,
    saida_2         TIMESTAMP NOT NULL,        -- Brasília (SSW)
    mesmo_cavalo    BOOLEAN NOT NULL,
    texto           TEXT NOT NULL,
    primeiro_visto  TIMESTAMP NOT NULL,        -- UTC
    ultimo_visto    TIMESTAMP NOT NULL,        -- UTC
    resolvido_em    TIMESTAMP,                 -- UTC; deixou de valer (cancelado / chegada lançada) antes do aviso
    avisado_em      TIMESTAMP                  -- UTC; NULL = ainda não foi no WhatsApp
)
"""


def garantir_tabela(cur):
    import ddl_seguro
    ddl_seguro.garantir(cur, DDL)


def gravar(cur, pares, agora_utc, lido_desde_brt):
    """Upsert dos pares vistos; o não avisado que sumiu (cancelado, chegada lançada) vira resolvido."""
    vistos = []
    for p in pares:
        vistos.append(p['chave'])
        cur.execute("""
            INSERT INTO carreta_dupla_alertas (chave, carreta, manifesto_1, manifesto_2, saida_2, mesmo_cavalo,
                                               texto, primeiro_visto, ultimo_visto)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
            ON CONFLICT (chave) DO UPDATE SET ultimo_visto = EXCLUDED.ultimo_visto, texto = EXCLUDED.texto,
                                              resolvido_em = NULL""",
                    (p['chave'], p['carreta'], p['a']['manifesto'], p['b']['manifesto'], p['b']['saida'],
                     p['mesmo_cavalo'], texto_par(p), agora_utc, agora_utc))
    cur.execute("""UPDATE carreta_dupla_alertas SET resolvido_em = %s
                    WHERE avisado_em IS NULL AND resolvido_em IS NULL AND saida_2 >= %s
                      AND NOT (chave = ANY(%s))""", (agora_utc, lido_desde_brt, vistos))
    return cur.rowcount


def _no_horario(agora_brt):
    try:
        ini, fim = [datetime.strptime(x.strip(), '%H:%M').time() for x in HORARIO.split('-')]
    except ValueError:
        return True
    return ini <= agora_brt.time() <= fim


def _numeros():
    out = []
    for x in DESTINATARIOS.split(','):
        d = re.sub(r'\D', '', x)
        if d:
            out.append(d if d.startswith('55') else '55' + d)
    return out


def _enviar_texto(numero, texto):
    try:
        r = requests.post(f'{UAZAPI_URL}/send/text', json={'number': numero, 'text': texto},
                          headers={'token': UAZAPI_TOKEN, 'Content-Type': 'application/json'}, timeout=30)
        if r.status_code in (200, 201):
            return True
        _logger.warning(f'carreta_dupla: UazAPI HTTP {r.status_code} — {r.text[:200]}')
    except Exception as e:                              # noqa: BLE001
        _logger.warning(f'carreta_dupla: UazAPI exceção: {e}')
    return False


def avisar(cur, agora_utc):
    """Manda numa mensagem só os pares confirmados (vistos numa rodada ANTERIOR e ainda valendo)."""
    if not (ENVIO_ATIVO and UAZAPI_URL and UAZAPI_TOKEN and _numeros()):
        return 0
    agora_brt = agora_utc - timedelta(hours=3)
    if not _no_horario(agora_brt):
        return 0
    cur.execute("""SELECT chave, texto FROM carreta_dupla_alertas
                    WHERE avisado_em IS NULL AND resolvido_em IS NULL
                      AND primeiro_visto < %s AND ultimo_visto = %s AND saida_2 >= %s
                    ORDER BY saida_2""", (agora_utc, agora_utc, agora_brt - timedelta(hours=RECENTE_H)))
    linhas = cur.fetchall()
    if not linhas:
        return 0
    n = len(linhas)
    texto = mensagem_de([t for _, t in linhas])
    ok = 0
    for i, numero in enumerate(_numeros()):
        if i:
            time.sleep(INTERVALO_ENVIO_SEG)
        ok += bool(_enviar_texto(numero, texto))
    if ok:
        cur.execute("UPDATE carreta_dupla_alertas SET avisado_em = %s WHERE chave = ANY(%s)",
                    (agora_utc, [c for c, _ in linhas]))
    return n if ok else 0


# ── Rodada e laço ────────────────────────────────────────────────────────────

def ler(token=None, dias=LER_DIAS, dax=None):
    if dax is None:
        from embarques_auto import _dax
        dax = lambda q: _dax(token, q)                  # noqa: E731
    desde = (datetime.utcnow() - timedelta(hours=3)).date() - timedelta(days=dias)
    return manifestos(dax(consulta(desde))), desde


def executar(log=print):
    from server import get_token, get_db
    agora = datetime.utcnow().replace(microsecond=0)
    mans, desde = ler(get_token())
    if not mans:
        log('⚠️  Carreta em dois manifestos: o 200 veio vazio — nada conferido')
        return {'ok': False}
    pares = detectar(mans)
    conn = get_db()
    try:
        with conn:
            with conn.cursor() as cur:
                garantir_tabela(cur)
                resolvidos = gravar(cur, pares, agora, datetime.combine(desde, datetime.min.time()))
        # O envio vem depois do commit: falha na UazAPI não desfaz a conferência.
        with conn:
            with conn.cursor() as cur:
                avisados = avisar(cur, agora)
    finally:
        conn.close()
    log(f'✅ Carreta em dois manifestos: {len(pares)} par(es) na janela ({len(mans)} manifestos desde '
        f'{desde:%d/%m}); {resolvidos} resolvido(s) antes do aviso; {avisados} avisado(s)')
    return {'ok': True, 'pares': len(pares), 'resolvidos': resolvidos, 'avisados': avisados}


def loop():
    """Depois de cada refresh novo do BI (+ ESPERA_MIN), nunca durante um. Nunca derruba o processo."""
    from server import get_token, CONFIG
    from ciot_conferencia import estado_refresh
    ultimo_ref = None
    falhou_em = None
    while True:
        try:
            agora = datetime.utcnow()
            if falhou_em is None or agora - falhou_em >= timedelta(minutes=30):
                fim, rodando = estado_refresh(get_token(), CONFIG['group_id'], CONFIG['dataset_id'])
                if (not rodando and fim is not None and fim != ultimo_ref
                        and agora >= fim + timedelta(minutes=ESPERA_MIN)):
                    executar()
                    ultimo_ref, falhou_em = fim, None
        except Exception as e:                          # noqa: BLE001
            print(f'⚠️  Carreta em dois manifestos: falha na rodada: {e}')
            falhou_em = datetime.utcnow()
        time.sleep(POLL_MIN * 60)


def _dry_run(dias):
    from server import get_token
    mans, desde = ler(get_token(), dias)
    pares = detectar(mans)
    print(f'{len(mans)} manifestos desde {desde:%d/%m} · {len(pares)} par(es)\n')
    if pares:
        print(mensagem(pares))


if __name__ == '__main__':
    if '--dry-run' in sys.argv:
        _d = int(sys.argv[sys.argv.index('--dias') + 1]) if '--dias' in sys.argv else LER_DIAS
        _dry_run(_d)
    else:
        print(__doc__)
