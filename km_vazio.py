# -*- coding: utf-8 -*-
"""KM VAZIO por veículo — aba Veículos (30/11/2026).

DE ONDE VEM. Da PERNA VAZIA do Embarques (`embarques_cargas` com `viagem_vazia`): o robô a deriva entre
duas cargas do mesmo conjunto — do destino da carga A até a origem da carga B — e ela leva a equipe da
carga B (cavalo, carreta, motorista). O km é o da ROTA PLANEJADA da perna (`distancia_planejada_km`,
ORS), a mesma natureza do "KM Rota" da tela, que é o km de rota do manifesto: as duas colunas somam.

SEM RATEIO. A perna é do conjunto (o embarque é aberto por um conjunto): o cavalo leva o km inteiro, a
carreta leva o km inteiro (as duas, no bitrem), o motorista leva o km inteiro. Mesma régua do KM Rota,
que também é inteiro em cada recorte.

MÊS. O da perna (`data_carregamento`, o início do vazio). O KM Rota é pela competência do CTRB: na
virada do mês os dois podem cair em meses vizinhos.

VALIDADO em set/26 (lab, contra o odômetro do rastreador `embarques_rastreio_dia`, cavalos da frota com
≥ 25 dias de leitura): carregado do Embarques = 83,6% do odômetro; carregado + vazio = 101,8%. Por perna,
o odômetro do trecho bate na mediana (1,13× frota, 1,06× agregado), mas a cauda é ruim (p90 5×: a janela
da perna pega o cavalo em outras coisas) — por isso o km é o roteirizado e o odômetro fica só como
conferência no painel lateral.

LIMITES. (1) A perna só nasce quando sai o manifesto seguinte: no mês corrente o vazio dos últimos dias
chega depois. (2) A rota é destino de A → origem de B: passagem pelo pátio no meio não entra.
(3) Truck sem carreta quase não tem perna (a derivação é pela carreta). (4) Terceiro não tem perna.
"""
import unicodedata
from collections import defaultdict

import placas as pl

TIPO = {'FROTA': 'FROTA', 'AGREGADO': 'AGREGADO'}   # tipo_operacao (Frota/Agregado) → Tipo Operacao da Auditoria
NOME_MAX = 30                                         # o Embarques guarda o nome do motorista em 30 letras


def _nome(s):
    return unicodedata.normalize('NFKD', str(s or '')).encode('ascii', 'ignore').decode().upper().strip()[:NOME_MAX]


def _f(v):
    return float(v) if v is not None else 0.0


def pernas(cur, meses, tipos=None):
    """As pernas vazias dos meses (lista 'AAAA-MM'), no tipo pedido (FROTA/AGREGADO/CARRETEIRO)."""
    if not meses:
        return []
    cur.execute("""
        SELECT c.numero, c.tipo_operacao, c.data_carregamento, c.data_saida_real, c.data_conclusao,
               c.cavalo_placa, c.carreta1_placa, c.carreta2_placa, c.motorista_nome,
               c.origem_cidade, c.origem_uf, d.cidade, d.uf, c.distancia_planejada_km, c.criada_por_robo
          FROM embarques_cargas c
          LEFT JOIN LATERAL (SELECT cidade, uf FROM embarques_cargas_destinos
                              WHERE carga_id = c.id ORDER BY ordem LIMIT 1) d ON TRUE
         WHERE c.viagem_vazia AND c.status <> 'Cancelada'
           AND c.data_carregamento >= to_date(%s, 'YYYY-MM')
           AND c.data_carregamento < (to_date(%s, 'YYYY-MM') + interval '1 month')
         ORDER BY c.data_carregamento, c.numero
    """, (min(meses), max(meses)))
    quer = set(tipos or ('FROTA', 'AGREGADO', 'CARRETEIRO'))
    out = []
    for (num, tp, dia, ini, fim, cav, c1, c2, mot, oc, ou, dc, du, km, robo) in cur.fetchall():
        if f'{dia:%Y-%m}' not in meses:
            continue
        tipo = TIPO.get(str(tp or '').upper())
        if tipo not in quer:
            continue
        out.append({'numero': num, 'tipo': tipo, 'data': f'{dia:%Y-%m-%d}',
                    'inicio': ini.isoformat() if ini else None, 'fim': fim.isoformat() if fim else None,
                    'cavalo': cav or '', 'carretas': [p for p in (c1, c2) if p], 'motorista': mot or '',
                    'origem': f'{oc or "—"}/{ou or ""}'.rstrip('/'), 'destino': f'{dc or "—"}/{du or ""}'.rstrip('/'),
                    'km': round(_f(km)), 'sem_km': km is None, 'manual': not robo})
    return out


def chaves(p, dim, cadastro=None):
    """A(s) chave(s) da perna no recorte — a mesma que a tela usa na linha (placa Mercosul ou nome)."""
    if dim == 'cavalo':
        return [pl.mercosul(p['cavalo'])] if p['cavalo'] else []
    if dim == 'carreta':
        return [pl.mercosul(x) for x in p['carretas']]
    if dim == 'motorista':
        return [_nome(p['motorista'])] if p['motorista'] else []
    if dim == 'proprietario':
        dono = (cadastro or {}).get(pl.mercosul(p['cavalo']), {}).get('proprietario') if p['cavalo'] else None
        return [dono or '(sem identificação)']
    return []


def _chave_linha(dim, valor):
    if dim in ('cavalo', 'carreta'):
        return pl.mercosul(valor)
    if dim == 'motorista':
        return _nome(valor)
    return valor


def anexar(rows, dim, lista, cadastro=None):
    """Põe `km_vazio` e `pernas_vazias` em cada linha (a chave da linha é `dim` + `tipo`, ANTES de trocar
    o rótulo pela placa do SSW). Devolve o resumo, com as pernas que não acharam linha (veículo sem CTRB
    no mês, placa vendida, tipo diferente) — elas ficam fora da tabela e do card, e o resumo diz quantas."""
    por = defaultdict(lambda: [0.0, 0])
    for p in lista:
        for k in chaves(p, dim, cadastro):
            a = por[(k, p['tipo'])]
            a[0] += p['km']
            a[1] += 1
    usadas = set()
    for r in rows:
        k = (_chave_linha(dim, r.get('dim')), r.get('tipo'))
        km, n = por.get(k, (0.0, 0))
        r['km_vazio'] = round(km)
        r['pernas_vazias'] = n
        if n:
            usadas.add(k)
    sobra = [(k, v) for k, v in por.items() if k not in usadas]
    return {'pernas': len(lista), 'km': round(sum(p['km'] for p in lista)),
            'sem_linha': sum(v[1] for _, v in sobra), 'km_sem_linha': round(sum(v[0] for _, v in sobra)),
            'sem_linha_chaves': sorted(f'{k[0]} ({k[1]})' for k, _ in sobra)[:30],
            'sem_km': sum(1 for p in lista if p['sem_km'])}


def _tem_coluna(cur, tabela, coluna):
    cur.execute("SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema() "
                "AND table_name = %s AND column_name = %s", (tabela, coluna))
    return cur.fetchone() is not None


def conferencia(cur, placa, meses, papel):
    """Conferência pelo ODÔMETRO DO RASTREADOR (`embarques_rastreio_dia`) para uma placa nos meses:
    odômetro do mês × carregado do Embarques (rota planejada, mesma régua da perna) + vazio. Não entra em
    conta nenhuma da tela — é para quem audita ver se o vazio fecha o que o caminhão rodou."""
    if not meses:
        return None
    g = list(set(pl.grafias(placa)) | {pl.limpar(placa)})
    ini, fim = min(meses), max(meses)
    cur.execute("""SELECT count(*), count(km_odo), COALESCE(sum(km_odo), 0)
                     FROM embarques_rastreio_dia
                    WHERE placa = ANY(%s) AND to_char(dia, 'YYYY-MM') = ANY(%s)""", (g, list(meses)))
    dias, dias_odo, odo = cur.fetchone()
    col = 'cavalo_placa' if papel == 'cavalo' else None
    filtro = (f"{col} = ANY(%s)" if col else "(carreta1_placa = ANY(%s) OR carreta2_placa = ANY(%s))")
    args = (g,) if col else (g, g)
    sem_cont = " AND continua_em IS NULL" if _tem_coluna(cur, 'embarques_cargas', 'continua_em') else ''
    cur.execute(f"""SELECT COALESCE(sum(distancia_planejada_km) FILTER (WHERE NOT viagem_vazia), 0),
                           count(*) FILTER (WHERE NOT viagem_vazia)
                      FROM embarques_cargas
                     WHERE {filtro} AND status <> 'Cancelada'{sem_cont}
                       AND to_char(data_carregamento, 'YYYY-MM') = ANY(%s)""", args + (list(meses),))
    carregado, n_carr = cur.fetchone()
    return {'dias': dias, 'dias_odometro': dias_odo, 'odometro': round(_f(odo)),
            'carregado': round(_f(carregado)), 'cargas': n_carr, 'ini': ini, 'fim': fim}


def detalhe(cur, dim, valor, meses, tipos, cadastro=None):
    """As pernas do veículo/pessoa (para o painel lateral) + a conferência pelo odômetro (placa)."""
    alvo = _chave_linha(dim, valor)
    lista = [p for p in pernas(cur, meses, tipos) if alvo in chaves(p, dim, cadastro)]
    out = {'pernas': lista, 'km': round(sum(p['km'] for p in lista)), 'n': len(lista)}
    if dim in ('cavalo', 'carreta'):
        c = conferencia(cur, valor, meses, dim)
        if c:
            c['vazio'] = round(out['km'])
            c['cobertura'] = (round((c['carregado'] + c['vazio']) / c['odometro'], 3) if c['odometro'] else None)
            c['cobertura_sem_vazio'] = round(c['carregado'] / c['odometro'], 3) if c['odometro'] else None
            out['conferencia'] = c
    return out
