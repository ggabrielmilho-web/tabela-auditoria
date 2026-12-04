# -*- coding: utf-8 -*-
"""Foto diária do 477 do mês que está fechando — para dizer o que mudou na DRE.

Por quê (04/12/2026): a DRE de um mês já fechado mudou de um dia para o outro (Operacional e Administrativo
caíram) e não deu para dizer QUAIS lançamentos saíram. O 477 é apagado e recarregado inteiro
todo dia no SLTBL-10 (~05:15), e todos os datasets do BI com ele recarregam depois. Não existe cópia de ontem.

O que faz: do dia 1º ao dia FOTO_477_ATE_DIA (padrão 10) de cada mês, depois de FOTO_477_HORA_BRT (padrão 07:00),
grava UMA vez por dia as linhas do 477 da competência do mês ANTERIOR (REF), já com o evento e o grupo como a DRE
os enxerga (carro de sócio = Retirada; fora do MAPA_DRE = grupo NULL, a DRE descarta). ~2 mil linhas por dia.

Só lê o BI e grava a própria tabela: restart não duplica (a chave é dia + REF) e o dia que falhou tenta de novo
no ciclo seguinte. `FOTO_477=false` desliga sem deploy.

Comparar: `comparar(cur, ref, de, ate)` ou `GET /api/dre/fotos-477?ref=AAAA-MM`. Identidade do lançamento =
(empresa, numlancto, parcela) — única na base (conferido em nov/26); assim, trocar o evento ou a competência
aparece como mudança daquela parcela, não como "saiu uma, entrou outra".
"""
import os
import time
from datetime import date, datetime, timedelta

INTERVALO_SEG = 15 * 60

DDL = """
CREATE TABLE IF NOT EXISTS dre_477_fotos (
    dia             DATE NOT NULL,          -- Brasília
    ref             VARCHAR(7) NOT NULL,    -- 'AAAA/MM', a competência do 477
    gravada_em      TIMESTAMP NOT NULL,     -- UTC
    importado_em    VARCHAR(25),            -- data_importacao do 477 no BI (a carga que a foto pegou)
    empresa         VARCHAR(10),
    numlancto       VARCHAR(20),
    parcela         VARCHAR(10),
    evento          VARCHAR(10),
    descr_evento    TEXT,                   -- o evento como a DRE o enxerga
    grupo           VARCHAR(30),            -- grupo do MAPA_DRE; NULL = fora do mapa (a DRE descarta)
    subgrupo        VARCHAR(40),
    fornecedor      TEXT,
    historico       TEXT,
    nfiscal         VARCHAR(30),
    vlr_final       NUMERIC(14,2),
    inclusao        VARCHAR(25),
    login           VARCHAR(40),
    sit_des         VARCHAR(10)
);
CREATE INDEX IF NOT EXISTS ix_dre_477_fotos_ref_dia ON dre_477_fotos (ref, dia);
"""

COLS = ('empresa', 'numlancto', 'parcela', 'evento', 'descr_evento', 'grupo', 'subgrupo', 'fornecedor',
        'historico', 'nfiscal', 'vlr_final', 'inclusao', 'login', 'sit_des')


def ligado():
    return os.getenv('FOTO_477', 'true').strip().lower() not in ('0', 'false', 'nao', 'não')


def _hora():
    try:
        h, m = [int(x) for x in os.getenv('FOTO_477_HORA_BRT', '07:00').strip().split(':')]
        if 0 <= h <= 23 and 0 <= m <= 59:
            return h, m
    except (ValueError, AttributeError):
        pass
    return 7, 0


def _ate_dia():
    try:
        return max(1, min(31, int(os.getenv('FOTO_477_ATE_DIA', '10'))))
    except ValueError:
        return 10


def ref_anterior(dia):
    """date(2026,12,4) → '2026/11'."""
    p = dia.replace(day=1) - timedelta(days=1)
    return f'{p.year}/{p.month:02d}'


def dia_a_gravar(agora_utc, ultimo_dia):
    """→ o dia (Brasília) a fotografar agora, ou None. Recebe UTC (relógio do container)."""
    agora = agora_utc - timedelta(hours=3)
    if agora.day > _ate_dia() or (agora.hour, agora.minute) < _hora():
        return None
    return None if ultimo_dia == agora.date() else agora.date()


def _txt(v, n=None):
    if v is None:
        return None
    s = str(v).strip()
    return s[:n] if n else s


def _num(v):
    try:
        return round(float(v or 0), 2)
    except (TypeError, ValueError):
        return 0.0


def gravar(cur, dia, ref, linhas, importado_em=None):
    """Grava a foto (dia, ref). Já existindo, não mexe (→ False)."""
    cur.execute(DDL)
    cur.execute('SELECT 1 FROM dre_477_fotos WHERE dia = %s AND ref = %s LIMIT 1', (dia, ref))
    if cur.fetchone():
        return False
    agora = datetime.utcnow().replace(microsecond=0)
    vals = [(dia, ref, agora, _txt(importado_em, 25), _txt(l.get('empresa'), 10), _txt(l.get('numlancto'), 20),
             _txt(l.get('parcela'), 10), _txt(l.get('evento'), 10), _txt(l.get('descr_evento')), _txt(l.get('grupo'), 30),
             _txt(l.get('subgrupo'), 40), _txt(l.get('fornecedor')), _txt(l.get('historico')), _txt(l.get('nfiscal'), 30),
             _num(l.get('vlr_final')), _txt(l.get('inclusao'), 25), _txt(l.get('login'), 40), _txt(l.get('sit_des'), 10))
            for l in linhas]
    cur.executemany(
        'INSERT INTO dre_477_fotos (dia, ref, gravada_em, importado_em, ' + ', '.join(COLS) + ') VALUES ('
        + ', '.join(['%s'] * (4 + len(COLS))) + ')', vals)
    return True


def dias(cur, ref):
    """[(dia, importado_em, linhas, total), ...] das fotos de uma REF."""
    cur.execute(DDL)
    cur.execute("""SELECT dia, MAX(importado_em), COUNT(1), SUM(vlr_final) FROM dre_477_fotos WHERE ref = %s
                   GROUP BY dia ORDER BY dia""", (ref,))
    return [(r[0], r[1], r[2], float(r[3] or 0)) for r in cur.fetchall()]


def _foto(cur, ref, dia):
    cur.execute('SELECT ' + ', '.join(COLS) + ' FROM dre_477_fotos WHERE ref = %s AND dia = %s', (ref, dia))
    out = {}
    for r in cur.fetchall():
        l = dict(zip(COLS, r))
        l['vlr_final'] = float(l['vlr_final'] or 0)
        k = (l['empresa'], l['numlancto'], l['parcela'])
        if k in out:   # não acontece hoje (chave única); se acontecer, soma em vez de esconder
            out[k]['vlr_final'] += l['vlr_final']
        else:
            out[k] = l
    return out


def diferencas(antes, depois):
    """Duas fotos {chave: linha} → {'linhas': [...], 'por_grupo': {grupo: delta}}.

    Cada linha: tipo 'saiu' | 'entrou' | 'mudou', o antes e o depois. O delta por grupo é o que a DRE sentiu:
    linha fora do MAPA_DRE (grupo None) entra como '(fora da DRE)'."""
    linhas, por_grupo = [], {}

    def soma(g, v):
        g = g or '(fora da DRE)'
        por_grupo[g] = round(por_grupo.get(g, 0) + v, 2)

    for k in sorted(set(antes) | set(depois), key=lambda x: tuple(str(y or '') for y in x)):
        a, d = antes.get(k), depois.get(k)
        if a and not d:
            linhas.append({'tipo': 'saiu', 'antes': a, 'depois': None, 'delta': -a['vlr_final']})
            soma(a['grupo'], -a['vlr_final'])
        elif d and not a:
            linhas.append({'tipo': 'entrou', 'antes': None, 'depois': d, 'delta': d['vlr_final']})
            soma(d['grupo'], d['vlr_final'])
        else:
            campos = [c for c in ('vlr_final', 'descr_evento', 'grupo', 'historico', 'fornecedor', 'nfiscal')
                      if (a[c] or '') != (d[c] or '')]
            if not campos:
                continue
            linhas.append({'tipo': 'mudou', 'antes': a, 'depois': d, 'campos': campos,
                           'delta': round(d['vlr_final'] - a['vlr_final'], 2)})
            soma(a['grupo'], -a['vlr_final'])
            soma(d['grupo'], d['vlr_final'])
    linhas.sort(key=lambda x: -abs(x['delta']))
    return {'linhas': linhas, 'por_grupo': {g: v for g, v in por_grupo.items() if abs(v) >= 0.005}}


def comparar(cur, ref, de=None, ate=None):
    """Compara duas fotos da REF (padrão: as duas últimas). → dict pronto para a API."""
    ds = [d[0] for d in dias(cur, ref)]
    if len(ds) < 2:
        return {'ref': ref, 'dias': [str(d) for d in ds], 'erro': 'precisa de duas fotos dessa competência'}
    ate = ate if ate in ds else ds[-1]
    ant = [d for d in ds if d < ate]
    if not ant:
        return {'ref': ref, 'dias': [str(d) for d in ds], 'erro': 'não há foto antes desse dia'}
    de = de if de in ant else ant[-1]
    r = diferencas(_foto(cur, ref, de), _foto(cur, ref, ate))
    return dict(r, ref=ref, de=str(de), ate=str(ate), dias=[str(d) for d in ds])


def loop(ler_fn, get_db):
    """ler_fn(ref) → (linhas, importado_em); get_db() → conexão psycopg2. Nunca derruba o processo."""
    h, m = _hora()
    print(f'✅ Foto do 477 LIGADA (dias 1–{_ate_dia()}, a partir das {h:02d}:{m:02d} BRT, competência do mês anterior)')
    ultimo = None
    while True:
        try:
            dia = dia_a_gravar(datetime.utcnow(), ultimo)
            if dia:
                ref = ref_anterior(dia)
                conn = get_db()
                try:
                    with conn, conn.cursor() as cur:
                        cur.execute(DDL)
                        cur.execute('SELECT 1 FROM dre_477_fotos WHERE dia = %s AND ref = %s LIMIT 1', (dia, ref))
                        if cur.fetchone():
                            ultimo = dia
                        else:
                            linhas, imp = ler_fn(ref)
                            if linhas:   # BI devolveu vazio: não dá o dia por feito, tenta no próximo ciclo
                                gravar(cur, dia, ref, linhas, imp)
                                print(f'📸 477: foto de {dia} gravada ({ref}, {len(linhas)} linhas, carga {imp})')
                                ultimo = dia
                finally:
                    conn.close()
        except Exception as e:
            print(f'⚠️  477: foto diária falhou: {e}')   # `ultimo` não anda: tenta no próximo ciclo
        time.sleep(INTERVALO_SEG)
