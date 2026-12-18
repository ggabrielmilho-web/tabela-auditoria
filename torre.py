# -*- coding: utf-8 -*-
"""TORRE DE CONTROLE — a consulta única (desenho acordado em 25/09/2026).

`montar(cur, dia=None)` devolve tudo o que a tela mostra, em dois modos:

  AO VIVO (dia=None ou hoje)
      o estado da carga é o STATUS; o "confere" cruza o status com as DATAS da carga, e a
      divergência aparece na tela (na 1ª simulação: 3 cargas 'No destino' sem chegada).

  RETRATO DE UM DIA (dia < hoje)
      o instante é a meia-noite daquele dia (Brasília) e o estado é DEDUZIDO DAS DATAS
      (criação, saída, chegada, desengate, conclusão). O status gravado é o de hoje e não serve
      para o passado — o worker muda status sem gravar log. É "o que hoje sabemos daquele dia",
      não "o que a tela mostrava naquele dia": o motor atemporal corrige datas depois, e o
      retrato do dia melhora junto.

Blocos:
    relogios   idade do GPS, dos documentos e do motor (só ao vivo)
    caixas     ESTOQUE no instante + FLUXO do dia + IDADE, por etapa
    frota      estado de cada carreta: carga ativa + GPS (até 12 h). NUNCA lê perna vazia —
               a perna é registro do passado (simulação de 25/09: 99,4% coerente sem ela)
    excecoes   o que precisa de alguém, com a regra que disparou
    proximas   coletas com prazo nas próximas 12 h × carretas livres (só ao vivo)

PRAZO DA ENTREGA (29/09/26, Gabriel): a prioridade é a ENTREGA AGENDADA que o embarcador escreve
na observação da ordem de coleta ("AGENDA 02/10" → `embarques_programacao.agendamento`, ligada à
carga por `carga_id`); vale até 23:59 de Brasília daquele dia. Sem ela, a conta dos 600 km/dia
com 20% de folga. Com agenda: "Entrega agendada vencida" (alta, também para carga que nem saiu),
"Vai atrasar" (a chegada estimada já não cabe no dia) e a pontualidade das chegadas do dia.

COLETA É ANÁLISE DO DIA (decisão do Gabriel, 25/09): entram as ordens cadastradas ou com
prazo no dia; ficam em aberto até a meia-noite e o dia seguinte começa limpo. O que ficou
para trás só aparece filtrando o dia anterior.

As consultas daqui só leem; desde 14–15/12/26 a Torre também GRAVA duas coisas, que nunca tocam a carga nem o motor:
a anotação da carreta (`anotar`) e o status manual (`marcar_status`). Painel igual para todos. O km NUNCA vem de
`embarques_cargas_rastreio_kpi`: o gate de 25/09 mostrou que diverge da tela em 184 de 407
viagens — produtividade/km entram depois, pela mesma função da tela.

TERCEIRO (09/10/26): desde 07/10 o robô abre carga de Terceiro (GPS do cavalo pela Insignia). A
CARGA entra nas caixas e nas exceções, com o GPS lido pela camada `fontes_gps`; a CARRETA não é
nossa e não entra na frota (que desde 14/12/26 lê 3S + Insignia — ver `_ultima_posicao_embarques`). Depois da
entrega, o terceiro fica até 48 h em "livres para carga" para ser aproveitado numa volta, com
contagem própria (`_terceiros_livres`). As ORDENS de Terceiro seguem só contadas.
"""
import os
import re
from collections import Counter
from datetime import date, datetime, timedelta

import _programacao
import ddl_seguro
import fontes_gps
import geocoding
import placas as pl

# ── réguas (defaults do desenho, calibradas na simulação de 25/09) ───────────────────────────
KM_DIA = float(os.getenv('KM_DIA_PADRAO', '600'))       # previsão até existir agendamento
FOLGA_PREVISAO = 1.20                                   # "atrasando" só com 20% de folga
FOLGA_CURTA_H = 4.0                                     # perna < 300 km: carga/descarga pesa
GPS_ATUAL_H = 12.0                                      # posição até 12 h vale como atual
R_PATIO_KM = 3.0                                        # pátio = Uberlândia (coordenada da Rizza)
# PÁTIOS (14/12/26, pedido do Gabriel): além de Uberlândia, o pátio de Aparecida de Goiânia. Raio PRÓPRIO, medido no GPS
# de mai–nov/26: o caminhão para a 200–400 m do ponto (22 placas) e quase nada entre 400 e 800 m; a 1,9 km e a 4 km há
# CLIENTES (cargas com destino Aparecida descarregando por horas) — o raio de 3 km de Uberlândia os chamaria de pátio.
# PÁTIO 2 DE UBERLÂNDIA (14/12/26): o Martins da Av. José Andraus Gassani — a carreta espera lá para descarregar e,
# vazia, fica para carregar (controle de boca). Centro = mediana das paradas das cargas do Martins antes de sair de
# Uberlândia (5.604 pontos, jul–out/26); 99% a até 370 m. Fica a 1,36 km da coordenada da Rizza, DENTRO dos 3 km do
# pátio de Uberlândia: por isso os pátios extras são testados ANTES (o mais específico ganha) — sem isso continuaria
# "pátio Uberlândia". Nenhum dos dois raios toca outro pátio.
# MARTINS DE HIDROLÂNDIA (14/12/26, BR-153, ~11 km ao sul do pátio de Aparecida): mesma régua — mediana das paradas das
# cargas do Martins antes de sair de Hidrolândia (4.151 pontos); as que chegam descarregam a 100–200 m do mesmo centro.
# Paradas até 600 m (p99 = 560 m) e ninguém de 700 m a 2 km: raio 700 m. 391 placa-dia parados ali SEM carga aberta
# (59 placas) — carreta vazia esperando carregar, o mesmo uso do Martins de Uberlândia.
PATIOS_EXTRA = (('Martins · Uberlândia', -18.86695, -48.28818, 0.4),
                ('Martins · Hidrolândia', -16.8808, -49.24926, 0.7),
                ('Aparecida de Goiânia', -16.78463279846297, -49.233786295177296, 0.5))
# OFICINAS (14/12/26, lista da manutenção): SÓ INFORMAM onde o veículo está — o "Onde está" diz "oficina X"; balde e
# situação ficam os de sempre (decisão do Gabriel: um balde próprio fica para depois). Coordenada do Google pelo endereço
# (ROOFTOP); raio de 100 m e só com o veículo PARADO — a Av. José Andraus Gassani é a do Martins e da Rizza, e passar na
# porta não é estar na oficina. As duas ficam dentro dos 3 km do pátio da Rizza (Posto de Molas a ~470 m dele): o GPS de
# ago–out/26 mostra paradas a até 100 m do Posto (15–18 placas) e o pátio da Rizza a partir de ~400 m; na Mecânica União
# quase nada (a 3S rastreia a carreta e quem vai à mecânica é o cavalo — com a Insignia o cavalo agora aparece).
OFICINAS = (('Posto de Molas Nova Esperança', -18.8715155, -48.2978362, 0.1),     # Av. José Andraus Gassani, 4990
            ('Mecânica União', -18.8688599, -48.2937543, 0.1))                   # R. Afonso Egídio de Souza, 167
LIM_DOC_SEM_SAIDA_H = 12.0
LIM_PARADA_ESTRADA_H = 4.0     # 30/11/26: era 2 h — C-2026-002785 (saiu 06:05, rodou 3h45, parou ~2h45 às 11 h: almoço/descanso)
                               # ia para "Precisa olhar" vermelho. De dia, parada só é problema a partir de 4 h — no
                               # cartão da frota E na lista, a mesma régua; abaixo é "parada curta na estrada" (trabalhando)
PARADA_JANELA_H = 72.0         # quanto olhar para trás para medir a parada: com 24 h, "parada há 24.0 h" era o TETO
                               # da medição (nenhum movimento em 24 h), não a parada — C-2026-002778, 30/11/26
# PARADA DO CARREGADO (30/11/26, Gabriel: "parada longe" não tem sentido — está no percurso de toda forma). "Longe" era
# longe do PÁTIO, o que todo caminhão em viagem está. O que importa: (1) se está NO PERCURSO ou FORA da rota planejada
# (a linha da ORS, que existe em 100% das cargas em rota) e (2) há quanto tempo. No percurso: só é problema passando
# de LIM_PARADA_ESTRADA_H (dia) / LIM_PARADA_NOITE_H (noite). Fora da rota (> R_ROTA_KM dela) por LIM_FORA_ROTA_H ou mais:
# alguém olha. Perto da origem ou do destino (30 km) nenhuma das duas acende: é carga/descarga.
R_ROTA_KM = 15.0
LIM_FORA_ROTA_H = 1.0
R_PONTA_KM = 30.0              # "perto da origem ou do destino": a mesma régua no cartão da frota e na lista (`_ponta`)
NAO_FECHADA_FOLGA_H = 12.0     # carga do mesmo veículo criada até 12 h depois da saída não conta (manifestos do mesmo dia)
LIM_PARADA_NOITE_H = 11.0      # 22h-6h (Brasília) é descanso: só acende passando da interjornada.
                               # Retrato de 19/09 à meia-noite: 10 "paradas na estrada" — motorista dormindo
LIM_NO_DESTINO_H = 24.0        # caixa "no destino" e "Esperando no cliente"
# 30/11/26: 12 h foi testado e REPROVADO no lab de 27/10 — 10 "Esperando no cliente" com o veículo
# posicionando no cliente há 13–21 h (a mediana medida em 25/09 é 21 h): metade das entregas viraria
# alerta. Fica 24 h; quem passa disso posicionando é a conclusão pelo cliente aguardando (âncora).
LIM_ESPERANDO_H = LIM_NO_DESTINO_H
# SEM POSIÇÃO (30/11/26, Gabriel): todo alerta ligado a uma carga diz quando o veículo está sem
# posicionar há mais que isso — "parada há 24 h" podia ser só falta de sinal (o teto da janela do
# `_tempo_parado`) e parecia problema da viagem. O Terceiro no destino sem posição vira AVISO
# explicado; o motor conclui a carga com 12 h sem posição (`terceiro_mudo_no_destino`).
SEM_POSICAO_H = 5.0
SINAL_JANELA_H = 24 * 60       # até onde procurar a última posição (a mostrar "há 47 d")
LIM_DESENGATADA_D = 3.0
PROXIMAS_H = 12
PARADO_KMH = 3.0
TERCEIRO_LIVRE_H = 48.0        # terceiro que entregou fica em "livres" até 48 h (decisão de 09/10/26)

ATIVAS = ('Aberta', 'Em rota', 'No destino', 'Desengatada')
BRT = timedelta(hours=3)


def _idade(h):
    """Horas → texto no MESMO formato da coluna da tela (`fmtIdade` do embarques-torre.html): "48 min", "12h06",
    "3,1 d". Antes os textos diziam "74.9 h" e "24.0 h" ao lado de "3,1 d" (30/11/26)."""
    if h is None:
        return '—'
    if h < 1:
        return f'{round(h * 60)} min'
    if h < 48:
        hh, mm = int(h), round((h % 1) * 60)
        hh, mm = (hh + 1, 0) if mm == 60 else (hh, mm)
        return f'{hh}h{mm:02d}'
    return f'{h / 24:.1f} d'.replace('.', ',')


def _dia_brt(t):
    """(início, fim) em UTC do dia de Brasília que contém `t` (UTC)."""
    d = (t - BRT).date()
    ini = datetime.combine(d, datetime.min.time()) + BRT
    return ini, ini + timedelta(days=1)


def _h(a, b):
    return (a - b).total_seconds() / 3600.0 if (a and b) else None


# ── cargas ──────────────────────────────────────────────────────────────────────────────────
def _etapa_pelas_datas(c, t):
    """O estado da carga em `t` deduzido SÓ das datas. No retrato é o estado; ao vivo é a
    outra metade do 'confere'."""
    if c['status'] == 'Cancelada':
        return 'fechada' if (c['atualizado'] and c['atualizado'] <= t) else _sem_cancelamento(c, t)
    return _sem_cancelamento(c, t)


def _sem_cancelamento(c, t):
    if c['conclusao'] and c['conclusao'] <= t:
        return 'fechada'
    if c['desengate'] and c['desengate'] <= t:
        return 'Desengatada'
    if c['chegada'] and c['chegada'] <= t:
        return 'No destino'
    if c['saida'] and c['saida'] <= t:
        return 'Em rota'
    return 'Aberta'


def _etapa_viva(c):
    """Ao vivo manda o STATUS. `Desengatada` COM conclusão já acabou para esta carga — a
    mercadoria seguiu em outra (§24); na 1ª simulação eram 14 desde 29/08 inflando o trânsito."""
    if c['status'] not in ATIVAS or (c['status'] == 'Desengatada' and c['conclusao']):
        return 'fechada'
    return c['status']


def _sql_agenda(cur):
    """Entrega agendada pelo cliente, da ORDEM DE COLETA ligada à carga (29/09/26: o embarcador
    escreve "AGENDA 02/10" na observação; `_programacao.ler_agendamento`). N ordens → 1 carga
    (a filial junta ordens num CTRC): vale a MENOR data. Sem a coluna (fita ainda não rodou
    depois do deploy), devolve NULL e a torre segue nos 600 km/dia."""
    cur.execute("SELECT 1 FROM information_schema.columns WHERE table_name='embarques_programacao' "
                "AND column_name='agendamento'")
    if not cur.fetchone():
        return "NULL::date, NULL::varchar"
    return ("""(SELECT p.agendamento FROM embarques_programacao p WHERE p.carga_id = c.id
                  AND p.agendamento IS NOT NULL ORDER BY p.agendamento LIMIT 1),
               (SELECT p.coleta_origem FROM embarques_programacao p WHERE p.carga_id = c.id
                  AND p.agendamento IS NOT NULL ORDER BY p.agendamento LIMIT 1)""")


def _cargas(cur, t, retrato):
    ini_dia, _ = _dia_brt(t)
    ag = _sql_agenda(cur)
    cur.execute(f"""
        SELECT c.id, c.numero, c.status, c.criado_em, c.data_saida_real, c.no_local_desde,
               c.data_conclusao, c.desengatada_em, c.encerrada_motivo, c.distancia_planejada_km,
               c.carreta1_placa, c.cavalo_placa, c.embarcador, c.origem_cidade,
               c.origem_latitude, c.origem_longitude, d.cidade, d.latitude, d.longitude,
               c.atualizado_em, c.motorista_nome, c.tipo_operacao, c.cliente_nome, c.origem_uf, d.uf, {ag}
          FROM embarques_cargas c
          LEFT JOIN embarques_cargas_destinos d ON d.carga_id = c.id
               AND d.ordem = (SELECT MIN(ordem) FROM embarques_cargas_destinos x WHERE x.carga_id = c.id)
         WHERE NOT COALESCE(c.viagem_vazia, FALSE)
           AND c.criado_em <= %s
           AND (c.status IN %s OR c.data_conclusao IS NULL OR c.data_conclusao >= %s
                OR c.atualizado_em >= %s)
    """, (t, ATIVAS, ini_dia, ini_dia))
    cols = ('id', 'numero', 'status', 'criado', 'saida', 'chegada', 'conclusao', 'desengate',
            'motivo', 'km_plan', 'carreta', 'cavalo', 'embarcador', 'origem', 'olat', 'olng',
            'destino', 'dlat', 'dlng', 'atualizado', 'motorista', 'tipo', 'cliente', 'origem_uf', 'destino_uf', 'agenda',
            'agenda_ordem')
    out = []
    for r in cur.fetchall():
        c = dict(zip(cols, r))
        c['etapa'] = _etapa_pelas_datas(c, t) if retrato else _etapa_viva(c)
        out.append(c)
    return out


def _marcar_nao_fechadas(cur, t, cargas):
    """VIAGEM NÃO FECHADA (30/11/26). Carga `Aberta`/`Em rota` cujo VEÍCULO já tem carga mais nova não está
    atrasada: ficou aberta. C-2026-002640 e C-002668 apareciam como "Atrasando" há 4–5 dias com o veículo
    tendo feito 4–5 cargas depois (a mais próxima do destino foi 570 e 123 km). O motor não fecha quando a
    carga nova é só do CAVALO (com outra carreta): pela regra, é desengate e "a viagem da carreta continua" —
    e o gatilho de desengate por GPS está desligado desde 19/09. Marca `c['nao_fechada']` com a carga mais
    nova e por onde casou ('carreta' manda sobre 'cavalo'). Só documento: sem GPS, sem custo."""
    for c in cargas:
        c['nao_fechada'] = None
    alvo = [c for c in cargas if c['etapa'] in ('Aberta', 'Em rota')]
    if not alvo:
        return
    desde = min(c['criado'] for c in alvo)
    cur.execute("""SELECT numero, criado_em, carreta1_placa, cavalo_placa FROM embarques_cargas
                    WHERE status <> 'Cancelada' AND NOT COALESCE(viagem_vazia, FALSE)
                      AND criado_em > %s AND criado_em <= %s""", (desde, t))
    novas = [dict(zip(('numero', 'criado', 'carreta', 'cavalo'), r)) for r in cur.fetchall()]
    por = {'carreta': {}, 'cavalo': {}}
    for x in novas:
        for papel in ('carreta', 'cavalo'):
            k = pl.mercosul(x[papel] or '')
            if k:
                por[papel].setdefault(k, []).append(x)
    for c in alvo:
        piso = (c['saida'] or c['criado']) + timedelta(hours=NAO_FECHADA_FOLGA_H)
        for papel in ('carreta', 'cavalo'):
            k = pl.mercosul(c[papel] or '')
            achadas = ([x for x in por[papel].get(k, []) if x['numero'] != c['numero'] and x['criado'] > piso]
                       if k else [])
            if achadas:
                x = min(achadas, key=lambda x: x['criado'])
                c['nao_fechada'] = {'via': papel, 'numero': x['numero'], 'criado': x['criado'],
                                    'mais': len(achadas) - 1}
                break


def _km_da_rota(cur, carga_id, lat, lng, cache):
    """Distância (km) da posição até a ROTA PLANEJADA da carga (vértice mais perto da polyline da ORS, que é densa:
    um ponto a cada poucas centenas de metros). None = carga sem rota traçada — aí só o tempo decide."""
    if carga_id not in cache:
        cur.execute("SELECT rota_planejada_polyline FROM embarques_cargas WHERE id = %s", (carga_id,))
        r = cur.fetchone()
        pts = None
        if r and r[0]:
            try:
                import ors_client
                pts = ors_client.decodificar_polyline(r[0])
            except Exception:
                pts = None
        cache[carga_id] = pts or None
    pts = cache[carga_id]
    if not pts or lat is None:
        return None
    import math
    k = math.cos(math.radians(lat))
    return min(math.hypot((p[0] - lat) * 110.57, (p[1] - lng) * 111.32 * k) for p in pts)


def _ponta(c, lat, lng):
    """(onde, km até o destino): 'destino' / 'origem' quando a posição está a até R_PONTA_KM dela, 'longe' quando está
    longe das duas, None quando a carga não tem as duas coordenadas (não dá para provar que está longe). Parada perto da
    ponta é carga/descarga, não problema. Até 17/12/26 só a lista de exceções perguntava isto, e a carreta parada na
    cidade onde carregou caía em "Precisa olhar" sem nenhum alerta que explicasse (C-2026-001894, C-2026-001920)."""
    d_dst = geocoding.km_entre(lat, lng, c['dlat'], c['dlng'])
    d_org = geocoding.km_entre(lat, lng, c['olat'], c['olng'])
    if d_dst is not None and d_dst <= R_PONTA_KM:
        return 'destino', d_dst
    if d_org is not None and d_org <= R_PONTA_KM:
        return 'origem', d_dst
    return (None if d_dst is None or d_org is None else 'longe'), d_dst


def _horas_viagem(c):
    horas = float(c['km_plan']) / (KM_DIA / 24.0)
    return horas + (FOLGA_CURTA_H if float(c['km_plan']) < 300 else 0.0)


def _previsao(c):
    """Chegada prevista pela régua dos 600 km/dia, por hora."""
    if not (c['saida'] and c['km_plan']):
        return None
    return c['saida'] + timedelta(hours=_horas_viagem(c))


def fim_da_agenda(ag):
    """Fim do dia agendado, em UTC: a data vem sem hora ("AGENDA 02/10"), então a carga está
    no prazo até 23:59 de Brasília daquele dia."""
    return datetime.combine(ag + timedelta(days=1), datetime.min.time()) + BRT


def prazo(c):
    """(instante-limite em UTC, régua). PRIORIDADE (Gabriel, 29/09/26): a entrega agendada da
    ordem de coleta; sem ela, a conta dos 600 km/dia com 20% de folga (que exige saída)."""
    if c.get('agenda'):
        return fim_da_agenda(c['agenda']), 'agenda'
    p = _previsao(c)
    if p:
        return c['saida'] + (p - c['saida']) * FOLGA_PREVISAO, '600 km/dia'
    return None, None


def _atrasando(c, t):
    """Passou do prazo e ainda não chegou. Com agenda vale também para carga que nem saiu."""
    lim, _ = prazo(c)
    return lim is not None and t > lim


def previsao_entrega(c, t):
    """O dia previsto da entrega, para MOSTRAR (Frota completa, 15/12/26), na mesma prioridade do `prazo`: a entrega
    agendada pelo cliente; sem ela, os 600 km/dia (sem a folga). `atrasada` = a mesma régua da exceção, e só
    enquanto a carga não chegou."""
    p = _previsao(c)
    if not (c.get('agenda') or p):
        return None
    dia, regua = (c['agenda'], 'agenda') if c.get('agenda') else ((p - BRT).date(), '600 km/dia')
    return {'dia': dia.isoformat(), 'regua': regua, 'atrasada': c['etapa'] != 'No destino' and _atrasando(c, t)}


def vai_atrasar(c, t):
    """Com agenda, ainda no prazo, mas a chegada estimada (600 km/dia, sem folga) cai depois
    do fim do dia agendado. Sem saída, a estimativa parte de agora."""
    if not c.get('agenda') or not c['km_plan'] or _atrasando(c, t):
        return None
    h = timedelta(hours=_horas_viagem(c))
    eta = max(t, c['saida'] + h) if c['saida'] else t + h
    return eta if eta > fim_da_agenda(c['agenda']) else None


# ── ordens de coleta (análise do DIA) ──────────────────────────────────────────────────────
def _estado_ordem_em(o, t):
    """Espelha `_programacao.derivar_estado`, mas no instante `t`, pelos horários — ao vivo
    e no retrato é a mesma régua. `documento emitido` não tem hora no dado: conta a partir da
    coleta marcada (quando houver) ou da carga criada."""
    if o['cancelada'] and o['cancelada'] <= t:
        return 'cancelada'
    if o['carga_criada'] and o['carga_criada'] <= t:
        return 'carga'
    if o['ctrc'] and ((o['coletada'] and o['coletada'] <= t) or t >= o['ultima_vez']):
        return 'documento emitido'
    if o['comandada'] and o['comandada'] <= t:
        return 'vencida sem documento' if (o['limite'] and o['limite'] < t) else 'aguardando manifesto'
    if o['limite'] and o['limite'] < t:
        return 'vencida sem documento'
    return 'sem veículo'


def _utc(col):
    """Carimbo do 157 (hora de Brasília sem fuso) → UTC sem fuso, o relógio da torre. Até
    06/10/26 a torre lia o limite como se fosse UTC: a coleta vencia 3 h antes e o texto da
    exceção mostrava o limite 3 h adiantado (`- BRT` em cima de um valor que já era BRT)."""
    return f"(({col} AT TIME ZONE 'America/Sao_Paulo') AT TIME ZONE 'UTC')"


def _ordens_do_dia(cur, t):
    cur.execute("SELECT to_regclass('embarques_programacao') IS NOT NULL")
    if not cur.fetchone()[0]:
        return []
    ini, fim = _dia_brt(t)
    cur.execute(f"""
        SELECT p.coleta_origem, {_utc('p.limite_em')}, {_utc('p.cadastrada_em')}, {_utc('p.comandada_em')},
               {_utc('p.coletada_em')}, {_utc('p.cancelada_em')},
               p.ctrc_gerado, p.embarcador, p.cavalo, p.carreta, p.reme_cidade,
               p.dest_cidade, COALESCE(p.tipo_frota, ''), c.criado_em, c.numero, p.ultima_vez, p.motorista
          FROM embarques_programacao p
          LEFT JOIN embarques_cargas c ON c.id = p.carga_id
         WHERE p.primeira_vez <= %s AND {_programacao.sql_com_usuario('p')}
           AND (({_utc('p.cadastrada_em')} >= %s AND {_utc('p.cadastrada_em')} < %s)
                OR ({_utc('p.limite_em')} >= %s AND {_utc('p.limite_em')} < %s))
    """, (t, ini, fim, ini, fim))
    cols = ('coleta', 'limite', 'cadastrada', 'comandada', 'coletada', 'cancelada', 'ctrc',
            'embarcador', 'cavalo', 'carreta', 'origem', 'destino', 'tipo', 'carga_criada',
            'carga_numero', 'ultima_vez', 'motorista')
    out = []
    for r in cur.fetchall():
        o = dict(zip(cols, r))
        o['estado'] = _estado_ordem_em(o, t)
        out.append(o)
    return out


def _ordens_proximas(cur, t, horas=PROXIMAS_H):
    """Ordens com prazo nas próximas horas, de qualquer dia de cadastro (ao vivo)."""
    cur.execute("SELECT to_regclass('embarques_programacao') IS NOT NULL")
    if not cur.fetchone()[0]:
        return []
    cur.execute(f"""
        SELECT coleta_origem, carreta, COALESCE(tipo_frota, '')
          FROM embarques_programacao
         WHERE sumiu_em IS NULL AND estado IN ('aguardando manifesto', 'sem veículo')
           AND {_programacao.sql_com_usuario()}
           AND {_utc('limite_em')} >= %s AND {_utc('limite_em')} < %s
    """, (t, t + timedelta(hours=horas)))
    return [{'coleta': a, 'carreta': b, 'tipo': c} for a, b, c in cur.fetchall()]


# ── caixas ─────────────────────────────────────────────────────────────────────────────────
def caixas(t, cargas, ordens, retrato):
    ini_dia, fim_dia = _dia_brt(t)
    no_dia = lambda x: x is not None and ini_dia <= x < fim_dia and x <= t
    ativas = [c for c in cargas if c['etapa'] in ATIVAS]

    nossas = [o for o in ordens if o['tipo'] != 'Terceiro']
    atendidas = [o for o in nossas if o['estado'] in ('carga', 'documento emitido')]
    col = {
        'do_dia': len(nossas),
        'atendidas': len(atendidas),
        'em_aberto': sum(1 for o in nossas if o['estado'] in ('aguardando manifesto', 'sem veículo')),
        'vencidas': sum(1 for o in nossas if o['estado'] == 'vencida sem documento'),
        'canceladas': sum(1 for o in nossas if o['estado'] == 'cancelada'),
        'terceiros': len(ordens) - len(nossas),
    }
    col['estoque'] = col['em_aberto'] + col['vencidas']

    doc = [c for c in ativas if c['etapa'] == 'Aberta']
    trans = [c for c in ativas if c['etapa'] in ('Em rota', 'Desengatada')]
    rota = [c for c in trans if c['etapa'] == 'Em rota']
    com_agenda = sum(1 for c in rota if c.get('agenda'))      # "X de Y em rota com entrega agendada": todas
    # viagem não fechada (o veículo já está em outra carga) não é atraso: conta à parte (30/11/26)
    doc_nf = [c for c in doc if c.get('nao_fechada')]
    rota_nf = [c for c in rota if c.get('nao_fechada')]
    doc = [c for c in doc if not c.get('nao_fechada')]
    rota = [c for c in rota if not c.get('nao_fechada')]
    dest = [c for c in ativas if c['etapa'] == 'No destino']
    out = {
        'coletas': col,
        'documento_sem_saida': {
            'estoque': len(doc) + len(doc_nf),
            'hoje_entraram': sum(1 for c in cargas if no_dia(c['criado'])),
            'hoje_sairam': sum(1 for c in cargas if no_dia(c['saida'])),
            'mais_12h': sum(1 for c in doc if (_h(t, c['criado']) or 0) >= LIM_DOC_SEM_SAIDA_H),  # sem as não fechadas
            # nem saiu e a entrega agendada já passou / já não cabe na viagem
            'agenda_vencida': sum(1 for c in doc if c.get('agenda') and _atrasando(c, t)),
            'vai_atrasar': sum(1 for c in doc if vai_atrasar(c, t)),
            'nao_fechadas': len(doc_nf),
        },
        'em_transito': {
            'estoque': len(trans),
            'hoje_entraram': sum(1 for c in cargas if no_dia(c['saida'])),
            'hoje_chegaram': sum(1 for c in cargas if no_dia(c['chegada'])),
            'atrasando': sum(1 for c in rota if _atrasando(c, t)),
            'atrasando_agenda': sum(1 for c in rota if c.get('agenda') and _atrasando(c, t)),
            'vai_atrasar': sum(1 for c in rota if vai_atrasar(c, t)),
            'com_agenda': com_agenda,
            'desengatadas': sum(1 for c in trans if c['etapa'] == 'Desengatada'),
            'nao_fechadas': len(rota_nf),
        },
        'no_destino': {
            'estoque': len(dest),
            'hoje_entraram': sum(1 for c in cargas if no_dia(c['chegada'])),
            'mais_24h': sum(1 for c in dest if (_h(t, c['chegada']) or 0) >= LIM_NO_DESTINO_H),
        },
        'entregues_no_dia': {
            'estoque': sum(1 for c in cargas if c['status'] == 'Entregue' and no_dia(c['conclusao'])),
        },
    }
    if not retrato:
        # CONFERE: status e datas têm de contar a mesma história.
        div = [c['numero'] for c in ativas if _etapa_pelas_datas(c, t) != c['etapa']]
        out['confere'] = {'ok': not div, 'abertas': len(ativas), 'n_divergentes': len(div),
                          'divergentes': div[:20]}
    return out


# ── frota ───────────────────────────────────────────────────────────────────────────────────
def _base_patio(cur):
    cur.execute("""SELECT latitude, longitude FROM municipios_ibge
                    WHERE cidade_normalizada IN ('UBERLANDIA', 'uberlandia') AND uf = 'MG' LIMIT 1""")
    r = cur.fetchone()
    return (float(r[0]), float(r[1])) if r else (-18.87572, -48.29714)


def _patios(cur):
    """(nome, lat, lng, raio_km) de cada pátio, na ordem em que são testados: PATIOS_EXTRA (raio pequeno) primeiro,
    Uberlândia (a coordenada de sempre, 3 km) por último — o Martins fica dentro dos 3 km de Uberlândia."""
    return PATIOS_EXTRA + (('Rizza · Uberlândia', *_base_patio(cur), R_PATIO_KM),)


def _oficina_de(pos):
    """Nome da oficina em que o veículo está PARADO, ou None (só informa — não muda balde nem situação)."""
    if not pos or pos[3] > PARADO_KMH:
        return None
    for nome, la, lo, r in OFICINAS:
        if geocoding.km_entre(pos[1], pos[2], la, lo) <= r:
            return nome
    return None


def _patio_de(lat, lng, patios):
    """Nome do pátio em que a posição está, ou None."""
    for nome, la, lo, r in patios:
        if geocoding.km_entre(lat, lng, la, lo) <= r:
            return nome
    return None


def _ultima_posicao(cur, placa, t, janela_h=168, camada=False):
    # `camada=True` lê pela `fontes_gps` (3S + Insignia), a mesma do worker e do motor — só a carga de Terceiro usa,
    # porque o cavalo dela só existe na Insignia (09/10/26). A frota NÃO usa a união: ela varre a `insignia_posicoes`
    # inteira a cada consulta (~140 por atualização); as duas fontes da frota saem do índice, em
    # `_ultima_posicao_embarques` (14/12/26).
    if not placa:
        return None
    fonte = f'{fontes_gps.historico(cur)} h' if camada else 'embarques_posicoes_historico h'
    cur.execute(f"""SELECT data_posicao, latitude, longitude, velocidade, cidade, uf, to_jsonb(h)->>'fonte'
                     FROM {fonte}
                    WHERE placa = ANY(%s) AND data_posicao BETWEEN %s AND %s
                    ORDER BY data_posicao DESC LIMIT 1""",
                (pl.grafias(placa), t - timedelta(hours=janela_h), t))
    r = cur.fetchone()
    # cidade/uf = etiqueta da 3S: serve para MOSTRAR onde está, nunca para decidir (ela já
    # etiquetou cidade a 100+ km — as réguas usam coordenada)
    # 7º campo (14/12/26): a fonte do ponto na camada ('3s', 'insignia'…); a tabela da 3S sozinha não tem a coluna
    return (r[0], float(r[1]), float(r[2]), float(r[3] or 0), r[4], r[5], r[6] or '3s') if r and r[1] is not None else None


def _ultima_insignia(cur, placa, t, janela_h):
    """Último ponto da Insignia da placa que a camada do Embarques aceitaria — o MESMO filtro de escopo
    (`fontes_gps._filtro_insignia`) e, para placa da 3S, só com o tapa-buraco ligado —, lido pelo ÍNDICE
    (PK placa_chave, em). A união `fontes_gps.historico()` varre a tabela da Insignia a cada consulta: pela
    frota inteira custava +2 s por atualização (medido em 14/12/26). Devolve (ponto, a placa é da 3S?)."""
    if not placa or not fontes_gps._ativo(cur):
        return None, False
    da_3s = f"EXISTS (SELECT 1 FROM embarques_veiculos_rastreio v WHERE {pl.sql_chave('v.placa')} = i.placa_chave)"
    aceita = fontes_gps._filtro_insignia('i') + (f' OR {da_3s}' if fontes_gps.buraco_ligado() else '')
    cur.execute(f"""SELECT i.em, i.lat, i.lng, i.velocidade, {da_3s}
                     FROM insignia_posicoes i
                    WHERE i.placa_chave = %s AND i.em BETWEEN %s AND %s AND ({aceita})
                    ORDER BY i.em DESC LIMIT 1""", (pl.mercosul(placa), t - timedelta(hours=janela_h), t))
    r = cur.fetchone()
    if not r or r[1] is None:
        return None, False
    return (r[0], float(r[1]), float(r[2]), float(r[3] or 0), None, None, 'insignia'), bool(r[4])


def _ultima_posicao_embarques(cur, placa, t, janela_h=168):
    """A última posição da placa pela régua do Embarques (`fontes_gps.atuais()`, 14/12/26, pedido do Gabriel: "lá
    já é mesclado — se um falhar tem o outro"). Placa da 3S: a 3S, e a Insignia só se for BURACO_ATUAL_MIN mais
    nova (tapa-buraco). Placa fora da 3S: a Insignia, dentro do escopo de produção (`todas`, conferido em 14/12/26)."""
    p3 = _ultima_posicao(cur, placa, t, janela_h)
    pi, da_3s = _ultima_insignia(cur, placa, t, janela_h)
    if pi is None:
        return p3
    if p3 is None:
        return pi
    if da_3s:
        return pi if pi[0] > p3[0] + timedelta(minutes=fontes_gps.BURACO_ATUAL_MIN) else p3
    return pi if pi[0] > p3[0] else p3


def _cidade_pos(cur, pos):
    """'Cidade/UF' de uma posição: a etiqueta da 3S; ponto sem etiqueta (Insignia) pela coordenada."""
    if not pos:
        return None
    if pos[4]:
        return f'{pos[4]}/{pos[5]}'
    m = geocoding.cidade_por_coord(pos[1], pos[2], cur.connection)
    return f'{m[0]}/{m[1]}' if m else None


def _doc(s):
    """Nº de documento sem espaço e pontuação — a mesma régua de `embarques_auto._norm`, que é
    como a fita grava a chave do manifesto ('UDI029513-2' na carga = 'UDI0295132' na fita)."""
    return re.sub(r'[^A-Za-z0-9]', '', str(s or '')).upper()


def _terceiros_livres(cur, t):
    """TERCEIRO QUE ACABOU DE ENTREGAR (decisão de 09/10/26). Não é carreta nossa, mas pode ser
    aproveitado numa volta: entra em "livres para carga" quando a carga dele vira Entregue — o
    mesmo instante da frota — e fica até TERCEIRO_LIVRE_H horas. Sai antes se aparecer documento
    novo com a placa dele (cavalo ou carreta):
      * carga nova (qualquer tipo, não cancelada);
      * ordem de coleta viva no instante — a que VENCE sem documento devolve ele à lista enquanto
        as 48 h não passaram (C-2026-001406: ordem RIO-000066 cadastrada 3 h depois da entrega,
        vencida às 08:00 do dia seguinte);
      * manifesto novo, pela fita — metade das voltas de terceiro de 12/09 a 07/10 não teve ordem.
    "Novo" = nasceu depois da carga entregue (a ordem que a originou e o manifesto dela vêm
    antes). Caso que motivou: C-2026-001405 (DPB4G53) entregou no Rio em 05/10 15:08 e pegou a
    volta RIO0033006 45 h depois. Posição pelo cavalo (`_gps_terceiro`); sem posição atual, vale
    a cidade da descarga — depois de ~24 h a Insignia costuma não ter mais ponto do cavalo."""
    cur.execute("""
        SELECT c.id, c.numero, c.carreta1_placa, c.cavalo_placa, c.motorista_nome, c.criado_em,
               c.data_conclusao, c.manifesto_origem, c.origem_cidade, d.cidade, d.uf, c.cliente_nome
          FROM embarques_cargas c
          LEFT JOIN embarques_cargas_destinos d ON d.carga_id = c.id
               AND d.ordem = (SELECT MIN(ordem) FROM embarques_cargas_destinos x WHERE x.carga_id = c.id)
         WHERE c.tipo_operacao = 'Terceiro' AND c.status = 'Entregue'
           AND NOT COALESCE(c.viagem_vazia, FALSE)
           AND c.data_conclusao > %s AND c.data_conclusao <= %s
         ORDER BY c.data_conclusao DESC""", (t - timedelta(hours=TERCEIRO_LIVRE_H), t))
    cols = ('id', 'numero', 'carreta', 'cavalo', 'motorista', 'criado', 'conclusao', 'manifesto',
            'origem', 'destino', 'uf', 'cliente')
    cands, vistos = [], set()
    for r in cur.fetchall():                    # a entrega mais recente de cada terceiro
        c = dict(zip(cols, r))
        k = pl.mercosul(c['cavalo'] or c['carreta'])
        if k and k not in vistos:
            vistos.add(k)
            c['grafias'] = sorted({g for p in (c['carreta'], c['cavalo']) if p for g in pl.grafias(p)})
            cands.append(c)
    if not cands:
        return []

    cur.execute("SELECT to_regclass('embarques_programacao') IS NOT NULL, to_regclass('fita_documentos') IS NOT NULL")
    tem_ordens, tem_fita = cur.fetchone()
    manifestos = []
    if tem_fita:
        # uma consulta para todos: as rodadas desde a carga mais antiga (PK começa por `rodada`)
        todas = sorted({g for c in cands for g in c['grafias']})
        cur.execute("""SELECT chave, rodada, replace(payload->>'placa_cavalo', '-', ''),
                              replace(payload->>'placa_carreta', '-', '')
                         FROM fita_documentos
                        WHERE rodada BETWEEN %s AND %s AND fonte = 'manifesto'
                          AND (replace(payload->>'placa_cavalo', '-', '') = ANY(%s)
                               OR replace(payload->>'placa_carreta', '-', '') = ANY(%s))""",
                    (min(c['criado'] for c in cands) - timedelta(days=1), t, todas, todas))
        manifestos = cur.fetchall()

    out = []
    for c in cands:
        g = c['grafias']
        cur.execute("""SELECT 1 FROM embarques_cargas
                        WHERE id <> %s AND status <> 'Cancelada' AND criado_em > %s AND criado_em <= %s
                          AND (cavalo_placa = ANY(%s) OR carreta1_placa = ANY(%s)) LIMIT 1""",
                    (c['id'], c['criado'], t, g, g))
        if cur.fetchone():
            continue
        if tem_ordens:
            cur.execute(f"""
                SELECT {_utc('p.limite_em')}, {_utc('p.comandada_em')}, {_utc('p.coletada_em')},
                       {_utc('p.cancelada_em')}, p.ctrc_gerado, p.ultima_vez, cc.criado_em
                  FROM embarques_programacao p
                  LEFT JOIN embarques_cargas cc ON cc.id = p.carga_id
                 WHERE (p.cavalo = ANY(%s) OR p.carreta = ANY(%s))
                   AND COALESCE(p.carga_id, -1) <> %s
                   AND {_utc('p.cadastrada_em')} > %s AND p.primeira_vez <= %s""",
                        (g, g, c['id'], c['criado'], t))
            ordens = [dict(zip(('limite', 'comandada', 'coletada', 'cancelada', 'ctrc', 'ultima_vez',
                                'carga_criada'), r)) for r in cur.fetchall()]
            if any(_estado_ordem_em(o, t) not in ('vencida sem documento', 'cancelada') for o in ordens):
                continue
        primeira = {}                           # 1ª vez que cada manifesto dele apareceu na fita
        for chave, rodada, cav, car in manifestos:
            if (cav in g or car in g) and _doc(chave) != _doc(c['manifesto']):
                primeira[chave] = min(rodada, primeira.get(chave, rodada))
        if any(c['criado'] < r <= t for r in primeira.values()):
            continue
        gps = _gps_terceiro(cur, c, t)
        atual = gps['estado'] != 'sem sinal'
        cidade = None
        if atual:
            m = geocoding.cidade_por_coord(gps['lat'], gps['lng'], cur.connection)
            cidade = f'{m[0]}/{m[1]}' if m else None
        descarga = f"{c['destino']}/{c['uf']}" if c['destino'] else None
        out.append({'carreta': c['carreta'] or c['cavalo'], 'chave': pl.mercosul(c['carreta'] or c['cavalo']),
                    'grupo': 'terceiro', 'estado': 'livre', 'carga': c['numero'], 'carga_id': c['id'],
                    'cavalo': c['cavalo'], 'motorista': c['motorista'], 'cliente': c['cliente'], 'tipo': 'Terceiro',
                    'rota': f"{c['origem'] or '?'} → {descarga or '?'}",
                    'posicao_idade_h': gps['posicao_idade_h'],
                    'via': 'cavalo' if gps['placa_gps'] == c['cavalo'] else 'carreta',
                    'lat': gps['lat'], 'lng': gps['lng'], 'cidade': cidade or descarga,
                    'no_patio': False, 'patio': None, 'balde': 'livres', 'posicao_atual': atual,
                    'descarregou_em': descarga, 'entregue_em': c['conclusao'].isoformat(),
                    'livre_ate': (c['conclusao'] + timedelta(hours=TERCEIRO_LIVRE_H)).isoformat()})
    return out


# ── Livres: última viagem, próxima coleta e anotação (14/12/26) ──────────────────────────────────────────
# Pedido do Gabriel: no Livres as colunas da carga (cavalo, motorista, carga, rota) ficavam vazias. O que serve a quem
# programa carga: de onde a carreta veio e há quanto tempo está parada, a coleta JÁ marcada para os próximos dias
# (a Torre só tirava do Livres a ordem de HOJE — em out/26, 92 carreta-dias "livres" já tinham coleta marcada) e o
# bilhete do operacional (as colunas "PÁTIO MARTINS MG/GO" da planilha deles: "CARGIL AG 10", "DEV SERRA 03").
PROXIMA_COLETA_DIAS = 7
# ORDEM QUE PASSOU DO LIMITE (18/12/26, pedido do Gabriel: a ordem do cavalo, com limite na véspera às 16:00 e ainda aberta,
# sumiu da linha dele): continua como próximo embarque, marcada como atrasada, até sair documento, ser cancelada, o PRÓPRIO
# veículo entrar numa carga nova depois dela ou passarem estes dias. Medido 08–18/12: de 56 vencidas sem documento, 44 já
# tinham manifesto do veículo depois — saem sozinhas; sobram as que o operacional precisa ver.
PROXIMA_ATRASO_DIAS = 3
# a placa da carga `c` como chave, no papel de carreta e no de cavalo/truck (uma placa só tem um papel)
_limpa = lambda col: f"upper(regexp_replace(coalesce({col}, ''), '[^A-Za-z0-9]', '', 'g'))"
_CHAVE_CARRETA = pl.sql_chave(_limpa('c.carreta1_placa'))
_CHAVE_CAVALO = pl.sql_chave(_limpa('c.cavalo_placa'))
ANOTACAO_MAX = 200
DDL_ANOTACOES = """
CREATE TABLE IF NOT EXISTS torre_anotacoes (
    id BIGSERIAL PRIMARY KEY,
    chave VARCHAR(10) NOT NULL,                 -- placa na chave Mercosul (as duas grafias juntas)
    placa VARCHAR(10) NOT NULL,                 -- a placa como a tela mostrava
    texto VARCHAR(200) NOT NULL DEFAULT '',     -- '' = anotação limpa
    por VARCHAR(120),
    em TIMESTAMP NOT NULL DEFAULT (now() AT TIME ZONE 'UTC'));
CREATE INDEX IF NOT EXISTS torre_anotacoes_chave_em ON torre_anotacoes (chave, em DESC)
"""


def anotar(cur, placa, texto, por):
    """Grava a anotação da carreta (append-only: a mais nova vale; texto vazio = limpa). Decisão do Gabriel
    (14/12/26): qualquer um com a aba Embarques escreve; quem e quando ficam gravados."""
    chave = pl.mercosul(placa)
    if not re.fullmatch(r'[A-Z]{3}[0-9][A-Z0-9][0-9]{2}', chave or ''):
        raise ValueError('placa inválida')
    ddl_seguro.garantir(cur, DDL_ANOTACOES)
    texto = re.sub(r'\s+', ' ', texto or '').strip()[:ANOTACAO_MAX]
    cur.execute("INSERT INTO torre_anotacoes (chave, placa, texto, por) VALUES (%s, %s, %s, %s) RETURNING em",
                (chave, pl.limpar(placa), texto, (por or '')[:120] or None))
    return {'chave': chave, 'texto': texto, 'por': por, 'em': cur.fetchone()[0].isoformat()}


def historico_anotacoes(cur, placa, limite=100):
    """Histórico das anotações da carreta (14/12/26, pedido do Gabriel: guardar para histórico — a tabela já é
    append-only; isto só LÊ). Da mais nova para a mais velha, cada uma com até quando valeu: a anotação seguinte
    ('trocada' ou 'limpa') ou a carga nova da carreta ('carga'), o que vier primeiro; sem fim = vale agora."""
    chave = pl.mercosul(placa)
    cur.execute("SELECT to_regclass('torre_anotacoes') IS NOT NULL")
    if not chave or not cur.fetchone()[0]:
        return []
    cur.execute("""SELECT texto, por, em FROM torre_anotacoes WHERE chave = %s ORDER BY em DESC, id DESC LIMIT %s""",
                (chave, limite))
    notas = [dict(zip(('texto', 'por', 'em'), r)) for r in cur.fetchall()][::-1]       # da mais velha à mais nova
    if not notas:
        return []
    cur.execute(f"""SELECT c.id, c.numero, c.criado_em FROM embarques_cargas c
                     WHERE %s IN ({_CHAVE_CARRETA}, {_CHAVE_CAVALO}) AND c.status <> 'Cancelada' AND NOT COALESCE(c.viagem_vazia, FALSE)
                       AND c.criado_em >= %s ORDER BY c.criado_em""", (chave, notas[0]['em']))
    cargas = cur.fetchall()
    out = []
    for i, n in enumerate(notas):
        prox = notas[i + 1] if i + 1 < len(notas) else None
        carga = next((c for c in cargas if c[2] > n['em']), None)
        fim = None
        if carga and (prox is None or carga[2] < prox['em']):
            fim = {'tipo': 'carga', 'em': carga[2].isoformat(), 'carga': carga[1], 'carga_id': carga[0]}
        elif prox is not None:
            fim = {'tipo': 'limpa' if not prox['texto'] else 'trocada', 'em': prox['em'].isoformat()}
        out.append({'texto': n['texto'], 'por': n['por'], 'em': n['em'].isoformat(), 'fim': fim})
    return out[::-1]


def _proximas_coletas(cur, t, papel):
    """{chave: [ordens de coleta marcadas de hoje a PROXIMA_COLETA_DIAS, ainda sem documento, da mais próxima em diante]},
    pela placa da carreta ou do cavalo (`papel`) escrita na ordem. A que passou do limite fica (`atrasada_h`): ver
    PROXIMA_ATRASO_DIAS."""
    proxima = {}
    cur.execute("SELECT to_regclass('embarques_programacao') IS NOT NULL")
    if not cur.fetchone()[0]:
        return proxima
    ini = t - timedelta(days=PROXIMA_ATRASO_DIAS)
    cur.execute(f"""
        SELECT p.coleta_origem, p.{papel}, {_utc('p.limite_em')}, {_utc('p.comandada_em')}, {_utc('p.coletada_em')},
               {_utc('p.cancelada_em')}, {_utc('p.cadastrada_em')}, p.ctrc_gerado, p.ultima_vez, c.criado_em,
               p.reme_nome, p.reme_cidade, p.dest_nome, p.dest_cidade, p.dest_uf, p.agendamento, p.cavalo,
               p.carreta, p.motorista, COALESCE(p.tipo_frota, '')
          FROM embarques_programacao p
          LEFT JOIN embarques_cargas c ON c.id = p.carga_id
         WHERE p.primeira_vez <= %s AND {_programacao.sql_com_usuario('p')}
           AND p.{papel} IS NOT NULL AND p.{papel} <> ''
           AND {_utc('p.limite_em')} >= %s AND {_utc('p.limite_em')} < %s""",
                (t, ini, t + timedelta(days=PROXIMA_COLETA_DIAS)))
    cols = ('coleta', 'placa', 'limite', 'comandada', 'coletada', 'cancelada', 'cadastrada', 'ctrc', 'ultima_vez',
            'carga_criada', 'remetente', 'origem', 'destinatario', 'destino', 'uf', 'agendamento', 'cavalo',
            'carreta', 'motorista', 'tipo')
    dia0 = _dia_brt(t)[0]
    ordens = [o for o in (dict(zip(cols, r)) for r in cur.fetchall())
              if (_estado_ordem_em(o, t), o['limite'] >= dia0) in (('aguardando manifesto', True), ('sem veículo', True))
              or _estado_ordem_em(o, t) == 'vencida sem documento']
    # a vencida sai quando o PRÓPRIO veículo entrou numa carga criada depois do cadastro da ordem (foi atendida sem ligar,
    # ou ele foi para outra). Vale para cada veículo: a carreta da ordem pode sair com outro cavalo e o cavalo seguir com ela
    vencidas = [o for o in ordens if o['limite'] < t]
    cargas = {}
    if vencidas:
        chave = _CHAVE_CARRETA if papel == 'carreta' else _CHAVE_CAVALO
        cur.execute(f"""SELECT {chave}, MAX(c.criado_em) FROM embarques_cargas c
                         WHERE {chave} = ANY(%s) AND c.status <> 'Cancelada' AND NOT COALESCE(c.viagem_vazia, FALSE)
                           AND c.criado_em BETWEEN %s AND %s GROUP BY 1""",
                    (sorted({pl.mercosul(o['placa']) for o in vencidas}), min(o['cadastrada'] or o['limite'] for o in vencidas), t))
        cargas = dict(cur.fetchall())
    for o in ordens:
        atraso = _h(t, o['limite']) if o['limite'] < t else None
        if atraso is not None and (cargas.get(pl.mercosul(o['placa'])) or datetime.min) > (o['cadastrada'] or o['limite']):
            continue
        proxima.setdefault(pl.mercosul(o['placa']), []).append({
            '_limite': o['limite'], '_cadastrada': o['cadastrada'],
            'motorista': o['motorista'], 'cavalo': o['cavalo'], 'carreta': o['carreta'], 'tipo': o['tipo'],
            'coleta': o['coleta'], 'limite': o['limite'].isoformat(), 'origem': o['origem'], 'remetente': o['remetente'],
            'destino': f"{o['destino']}/{o['uf']}" if o['destino'] and o['uf'] else o['destino'],
            'agendamento': o['agendamento'].isoformat() if o['agendamento'] else None,
            'atrasada_h': round(atraso, 1) if atraso is not None else None})
    for l in proxima.values():
        l.sort(key=lambda p: p['_limite'])
    return proxima


def _placas_da_carga(cur, placas_):
    """{chave: placa como o SSW a tem} para placas vindas da ORDEM de coleta, que as guarda convertidas para Mercosul
    (03/10/26: placa convertida não se mostra). Vale a grafia da carga mais recente; sem carga, a da própria ordem."""
    chaves = sorted({pl.mercosul(p) for p in placas_ if p})
    if not chaves:
        return {}
    cur.execute(f"""SELECT DISTINCT ON (k) k, placa FROM (
                        SELECT {_CHAVE_CARRETA} AS k, c.carreta1_placa AS placa, c.criado_em FROM embarques_cargas c
                         WHERE {_CHAVE_CARRETA} = ANY(%s) AND NOT COALESCE(c.viagem_vazia, FALSE)
                        UNION ALL
                        SELECT {_CHAVE_CAVALO}, c.cavalo_placa, c.criado_em FROM embarques_cargas c
                         WHERE {_CHAVE_CAVALO} = ANY(%s) AND NOT COALESCE(c.viagem_vazia, FALSE)) x
                     ORDER BY k, criado_em DESC""", (chaves, chaves))
    return {k: pl.limpar(p) for k, p in cur.fetchall()}


def _proximo_embarque(l, c, por_carreta, por_cavalo):
    """O próximo embarque de um conjunto ainda CARREGADO (17/12/26, pedido do Gabriel): a ordem já marcada para a carreta;
    sem ela, a do cavalo — que pode ser com OUTRA carreta, e aí a tela diz qual. A ordem da própria viagem atual que ainda
    não foi ligada ao documento (mesma origem, cadastrada até 12 h depois de a carga nascer) não é a próxima."""
    origem = geocoding.normalizar_cidade(c['origem'] or '')
    for via, mapa, placa in (('carreta', por_carreta, l['carreta']), ('cavalo', por_cavalo, l['cavalo'])):
        for p in mapa.get(pl.mercosul(placa or ''), []):
            if (geocoding.normalizar_cidade(p['origem'] or '') == origem and p['_cadastrada']
                    and p['_cadastrada'] <= c['criado'] + timedelta(hours=12)):
                continue
            outra = p['carreta'] and pl.mercosul(p['carreta']) != pl.mercosul(l['carreta'] or '')
            return {**{x: v for x, v in p.items() if x[0] != '_'}, 'via': via,
                    'outra_carreta': pl.limpar(p['carreta']) if via == 'cavalo' and outra else None}
    return None


def _livres_detalhe(cur, t, linhas, terceiros, papel='carreta'):
    """Acrescenta `ultima_viagem` e `proxima_coleta` (carreta vazia) e `anotacao` (toda linha). A anotação vale até
    a carreta entrar numa carga NOVA (decisão do Gabriel: o bilhete é daquela espera; o histórico fica na tabela).
    `papel='cavalo'`: as mesmas contas para as linhas de cavalo e truck, pela placa do cavalo."""
    coluna, chave_sql = (('c.carreta1_placa', _CHAVE_CARRETA) if papel == 'carreta' else ('c.cavalo_placa', _CHAVE_CAVALO))
    cur.execute(f"""
        SELECT DISTINCT ON (k) k, c.id, c.numero, c.status, c.cliente_nome, c.data_conclusao, c.criado_em,
               (SELECT d.cidade || COALESCE('/' || d.uf, '') FROM embarques_cargas_destinos d
                 WHERE d.carga_id = c.id ORDER BY d.ordem DESC LIMIT 1), c.motorista_nome
          FROM (SELECT {chave_sql} AS k, c.* FROM embarques_cargas c
                 WHERE {coluna} IS NOT NULL AND {coluna} <> '' AND c.status <> 'Cancelada'
                   AND NOT COALESCE(c.viagem_vazia, FALSE) AND c.criado_em BETWEEN %s AND %s) c
         ORDER BY k, c.criado_em DESC""", (t - timedelta(days=180), t))
    ultima = {r[0]: {'carga_id': r[1], 'carga': r[2], 'status': r[3], 'cliente': r[4],
                     'entregue_em': r[5].isoformat() if r[5] else None, 'criado': r[6], 'destino': r[7],
                     'motorista': r[8]}
              for r in cur.fetchall()}
    proxima = {k: l[0] for k, l in _proximas_coletas(cur, t, papel).items()}
    anot = {}
    cur.execute("SELECT to_regclass('torre_anotacoes') IS NOT NULL")
    if cur.fetchone()[0]:
        cur.execute("""SELECT DISTINCT ON (chave) chave, texto, por, em FROM torre_anotacoes
                        WHERE em <= %s ORDER BY chave, em DESC""", (t,))
        for k, texto, por, em in cur.fetchall():
            u = ultima.get(k)
            if texto and not (u and u['criado'] > em):     # carga nova depois do bilhete: ele era da espera anterior
                anot[k] = {'texto': texto, 'por': por, 'em': em.isoformat()}
    st = _status_vigentes(cur, t, ultima)            # 14/12/26: o status manual (Frota completa)
    for l in linhas + terceiros:
        k = l['chave']
        l['anotacao'] = anot.get(k)
        l['status_manual'] = st.get(k)
        if l['grupo'] == 'vazia':
            u = ultima.get(k)
            l['ultima_viagem'] = {x: v for x, v in u.items() if x != 'criado'} if u else None
            pc = proxima.get(k)
            l['proxima_coleta'] = {x: v for x, v in pc.items() if x[0] != '_'} if pc else None


def _tipo_ordem(o):
    """Vínculo da carreta sem carga: o da ordem de coleta que ela vai buscar, se for Agregado; senão Frota."""
    return 'Agregado' if o and (o.get('tipo') or '').lower() == 'agregado' else 'Frota'


def _cidade_uf(cidade, uf):
    return f'{cidade}/{uf}' if cidade and uf else cidade or None


def _linha(cur, t, p, placa, c, ordem, patios, rotas, veiculo='Carreta', cavalo_da_ordem=None):
    """A linha de UM veículo: a carga em andamento `c` (ou a `ordem` de coleta que ele vai buscar) + a posição. Régua
    única da carreta (Torre e Veículos Rizza) e, desde 17/12/26, do cavalo e do truck da Rizza (só Veículos Rizza)."""
    # 14/12/26: carreta e cavalo pela régua do Embarques (3S + Insignia, com o escopo e o tapa-buraco de produção).
    # Antes a frota lia só a 3S — em produção o escopo é `todas` e o Embarques via o que a Torre não via.
    pos = _ultima_posicao_embarques(cur, p, t)
    via = 'carreta'
    # 17/12/26: a carreta sem sinal também usa o cavalo quando ainda está INDO COLETAR — sem carga aberta, ele só aparece na
    # ordem de coleta, e a linha ficava "sem posição" com o cavalo rastreado ao lado
    cavalo = (c['cavalo'] if c else cavalo_da_ordem) if veiculo == 'Carreta' else None
    if (pos is None or _h(t, pos[0]) > GPS_ATUAL_H) and cavalo:
        pc = _ultima_posicao_embarques(cur, cavalo, t)      # com os dois mudos, vale a posição mais nova das duas
        if pc and (pos is None or pc[0] > pos[0]):
            pos, via = pc, 'cavalo'
    camada = bool(pos) and pos[6] != '3s'           # a parada se mede na mesma camada do ponto
    idade = _h(t, pos[0]) if pos else None
    atual = idade is not None and idade <= GPS_ATUAL_H
    anda = atual and pos[3] > PARADO_KMH
    patio = _patio_de(pos[1], pos[2], patios) if atual else None
    no_patio = patio is not None
    if c:
        grupo = 'carregada'
        if c['etapa'] == 'Desengatada':
            est = 'desengatada'
        elif c['etapa'] == 'No destino':
            est = 'no cliente'
        elif c['etapa'] == 'Aberta':
            est = 'aguardando saída'
        elif not atual:
            est = 'sem sinal'
        elif anda:
            est = 'rodando'
        else:
            est = 'parada no pátio' if no_patio else 'parada fora'
    else:
        grupo = 'vazia'
        if ordem:
            est = 'a caminho da coleta'
        elif not atual:
            est = 'sem sinal'
        elif anda:
            est = 'rodando'
        else:
            est = 'pátio' if no_patio else 'parada fora'
    # a parada se mede no MESMO aparelho que deu a posição (30/11/26): com a carreta muda e a posição do
    # cavalo, medir na carreta devolvia o teto da janela (24 h) e virava "olhar" sem o veículo estar parado
    # carregada parada fora do pátio: no percurso ou FORA da rota planejada (30/11/26) — depois do if/else, que
    # é onde o grupo e o estado já estão decididos
    km_rota = None
    if grupo == 'carregada' and est == 'parada fora':
        km_rota = _km_da_rota(cur, c['id'], pos[1], pos[2], rotas)
        ponta, _ = _ponta(c, pos[1], pos[2])
        if ponta != 'longe':
            est = {'destino': 'parada perto do destino', 'origem': 'parada perto da origem'}.get(ponta, 'parada sem ponta')
        elif km_rota is not None and km_rota > R_ROTA_KM:
            est = 'fora da rota'
    balde = _balde(cur, grupo, est, c['cavalo'] if (via == 'cavalo' and c) else p, t, c, camada)
    return {'carreta': placa if veiculo == 'Carreta' else (c['carreta'] or None) if c else None, 'chave': p,
            'placa': placa, 'veiculo': veiculo, 'grupo': grupo, 'estado': est, 'carga': c['numero'] if c else None,
            'carga_id': c['id'] if c else None, 'cavalo': c['cavalo'] if c else None if veiculo == 'Carreta' else placa,
            'motorista': c['motorista'] if c else None, 'cliente': c['cliente'] if c else None,
            # Vínculo (14/12/26, regra do Gabriel): a carreta é da Rizza — é Frota até um agregado
            # engatar nela; quem diz é a carga em andamento (ou a ordem de coleta), não a última
            'tipo': c['tipo'] if c else _tipo_ordem(ordem),
            'rota': f"{c['origem'] or '?'} → {c['destino'] or '?'}" if c else None,
            'origem': _cidade_uf(c['origem'], c['origem_uf']) if c else None,
            'destino': _cidade_uf(c['destino'], c['destino_uf']) if c else None,
            'previsao': previsao_entrega(c, t) if c else None,
            'posicao_idade_h': round(idade, 1) if idade is not None else None, 'via': via,
            'lat': pos[1] if pos else None, 'lng': pos[2] if pos else None,
            'cidade': _cidade_pos(cur, pos) if atual else None,
            'cidade_ultima': _cidade_pos(cur, pos) if pos and not atual else None, 'fonte': pos[6] if pos else None,
            'camada': camada,
            'no_patio': no_patio, 'patio': patio, 'balde': balde,
            'oficina': _oficina_de(pos) if atual else None,
            'km_rota': round(km_rota, 1) if km_rota is not None else None}


def frota(cur, t, cargas, ordens, dias=30, extras=()):
    """Estado de cada carreta que teve carga (Frota/Agregado) nos últimos `dias`.

    O filtro de tipo era implícito — até 07/10/26 o robô só abria Frota/Agregado. Quando passou a
    abrir Terceiro, a carreta do terceiro entrou aqui como se fosse nossa: em viagem, "sem sinal"
    (a 3S não a vê; C-2026-001407 e C-001417 no dump de 08/10, com a Insignia tendo posição do
    cavalo de ~50 min antes); depois da entrega, 30 dias contando como carreta "livre"."""
    # `extras` (14/12/26, aba Frota completa): placas cruas a incluir mesmo sem carga nos `dias` — a carreta da
    # Rizza parada há 40 dias, que a Torre não mostra e a planilha do operacional mostra
    cur.execute("""SELECT carreta1_placa, MAX(criado_em) FROM embarques_cargas
                    WHERE carreta1_placa IS NOT NULL AND carreta1_placa <> ''
                      AND tipo_operacao IN ('Frota', 'Agregado')
                      AND NOT COALESCE(viagem_vazia, FALSE) AND criado_em BETWEEN %s AND %s
                    GROUP BY 1 ORDER BY 2 DESC""",
                (t - timedelta(days=dias), t))
    linhas_c = cur.fetchall()
    cruas = [r[0] for r in linhas_c] + [e for e in extras if e]
    base = {pl.mercosul(c) for c in cruas}
    # a carreta em manutenção há 40 dias, sem carga, também aparece (15/12/26) — o cavalo/truck marcado em Veículos
    # Rizza não: a Torre é por carreta (17/12/26)
    com_status = _placas_com_status(cur, t)
    motores = _so_cavalos(cur, com_status)
    cruas += [x for x in com_status if pl.mercosul(x) not in motores]
    # chave Mercosul junta as duas grafias; o que se MOSTRA é a placa da carga (a do SSW) —
    # a chave convertida é uma placa que não existe (GZQ3A80 para a GZQ3080, 03/10/2026)
    rot = pl.rotulos(cruas)
    carretas = sorted({pl.mercosul(c) for c in cruas if pl.mercosul(c)})
    patios = _patios(cur)
    rotas = {}
    ativa_por = {pl.mercosul(c['carreta']): c for c in cargas if c['etapa'] in ATIVAS and c['carreta']}
    coleta_por = {pl.mercosul(o['carreta']): o for o in ordens
                  if o['estado'] == 'aguardando manifesto' and o['carreta']}
    # o cavalo da ordem só fala pela carreta se não estiver em outra viagem (a ordem marcada para depois)
    em_viagem = {pl.mercosul(c['cavalo']) for c in cargas
                 if c['cavalo'] and c['etapa'] in ATIVAS and c['etapa'] != 'Desengatada' and not c.get('nao_fechada')}
    linhas = []
    for p in carretas:
        o = coleta_por.get(p)
        cav = o['cavalo'] if o and o['cavalo'] and pl.mercosul(o['cavalo']) not in em_viagem else None
        linhas.append(_linha(cur, t, p, rot.get(p, p), ativa_por.get(p), o, patios, rotas, cavalo_da_ordem=cav))
    # Terceiro recém-entregue entra no balde "livres" com contagem própria (grupo 'terceiro'):
    # `total` e `por_estado` seguem sendo a NOSSA frota (Frota + Agregado).
    terceiros = _terceiros_livres(cur, t)
    _livres_detalhe(cur, t, linhas, terceiros)
    linhas = [l for l in linhas if l['chave'] in base or l['status_manual']]      # o status já tinha saído: não entra
    cont = Counter((l['grupo'], l['estado']) for l in linhas)
    todas = linhas + terceiros
    # 15/12/26 (Gabriel): o 4º balde é o STATUS MANUAL — a carreta marcada sai do balde dela enquanto o status valer (a
    # que está em manutenção não é oferecida como livre). `balde_auto` = onde ela estaria (e volta quando o status sai).
    for l in todas:
        l['balde_auto'] = l['balde']
        if l['status_manual']:
            l['balde'] = 'status'
    baldes = {b: Counter() for b in BALDES}
    for l in todas:
        baldes[l['balde']][l['status_manual']['status'] if l['balde'] == 'status' else l['grupo'] + ':' + l['estado']] += 1
    livres_cidade = Counter(f"oficina {l['oficina']}" if l.get('oficina') else
                            f"{l['patio']} (pátio)" if l['no_patio'] else
                            (l['cidade'] or ('sem GPS' if l['estado'] == 'sem sinal' else 'sem cidade'))
                            for l in todas if l['balde'] == 'livres')
    return {'total': len(linhas), 'terceiros_livres': len(terceiros),
            'por_estado': [{'grupo': g, 'estado': e, 'n': n} for (g, e), n in sorted(cont.items())],
            'baldes': [{'id': b, 'n': sum(baldes[b].values()),
                        'detalhe': [{'estado': k, 'n': v} for k, v in baldes[b].most_common()]} for b in BALDES],
            'livres_por_cidade': [{'cidade': k, 'n': v} for k, v in livres_cidade.most_common()],
            'carretas': todas, '_rotulos': rot}


# OS QUATRO BALDES DA FROTA (25/09, pedido do Gabriel): doze estados técnicos viraram as três
# perguntas de quem programa carga — quem está trabalhando, quem está livre para carregar, quem
# precisa que eu olhe — mais, desde 15/12/26, o STATUS MANUAL no lugar do "Sem informação" (pedido do Gabriel: com
# documento abre viagem, então ou a carreta está carregada ou está livre; sem GPS é só um aviso na situação — a
# exceção "Rastreador sem sinal" segue cobrando a carregada muda).
BALDES = ('trabalhando', 'livres', 'olhar', 'status')


def _balde(cur, grupo, est, placa, t, c, camada=False):
    if grupo == 'vazia':
        return 'trabalhando' if est == 'a caminho da coleta' else 'livres'
    if est == 'desengatada':
        return 'olhar'
    if est == 'fora da rota':
        return 'olhar' if _tempo_parado(cur, placa, t, camada=camada) >= LIM_FORA_ROTA_H else 'trabalhando'
    if est == 'parada fora':
        # parada curta (almoço, posto) é viagem normal; só vira "olhar" com a MESMA régua da exceção
        # "Parada longa no percurso" — LIM_PARADA_ESTRADA_H de dia, LIM_PARADA_NOITE_H à noite. A parada perto da
        # origem/destino tem estado próprio e não chega aqui (`_ponta`)
        hora_brt = (t - BRT).hour
        limite = LIM_PARADA_NOITE_H if (hora_brt >= 22 or hora_brt < 6) else LIM_PARADA_ESTRADA_H
        return 'olhar' if _tempo_parado(cur, placa, t, camada=camada) >= limite else 'trabalhando'
    return 'trabalhando'


# ── exceções ────────────────────────────────────────────────────────────────────────────────
def _tempo_parado(cur, placa, t, janela_h=24, camada=False):
    """Há quantas horas a placa está parada (último ponto em movimento → t).
    `camada`: o mesmo critério de `_ultima_posicao` — só a carga de Terceiro lê pela `fontes_gps`."""
    fonte = f'{fontes_gps.historico(cur)} h' if camada else 'embarques_posicoes_historico'
    cur.execute(f"""SELECT MAX(data_posicao) FROM {fonte}
                    WHERE placa = ANY(%s) AND data_posicao BETWEEN %s AND %s AND velocidade > %s""",
                (pl.grafias(placa), t - timedelta(hours=janela_h), t, PARADO_KMH))
    r = cur.fetchone()[0]
    return _h(t, r) if r else float(janela_h)


def _gps_terceiro(cur, c, t):
    """Posição da carga de Terceiro em viagem, no formato da linha da frota que as exceções leem.

    Terceiro não entra na frota (a carreta não é nossa), mas a viagem segue precisando de GPS para
    "Parada na estrada" e "Rastreador sem sinal". Vale a posição mais recente entre carreta e
    cavalo — na prática o cavalo, o único que a GR rastreia (HANDOFF-INSIGNIA §16.4). "Sem sinal"
    só quando nenhuma fonte tem posição nas últimas GPS_ATUAL_H horas. `placa_gps` diz de qual
    placa veio, para a parada ser medida no mesmo aparelho."""
    pos, placa = None, None
    for p in (c['carreta'], c['cavalo']):
        q = _ultima_posicao(cur, p, t, camada=True) if p else None
        if q and (pos is None or q[0] > pos[0]):
            pos, placa = q, p
    idade = _h(t, pos[0]) if pos else None
    if idade is None or idade > GPS_ATUAL_H:
        return {'estado': 'sem sinal', 'placa_gps': placa or c['cavalo'] or c['carreta'],
                'lat': None, 'lng': None, 'posicao_idade_h': round(idade, 1) if idade is not None else None}
    return {'estado': 'rodando' if pos[3] > PARADO_KMH else 'parada fora', 'placa_gps': placa,
            'lat': pos[1], 'lng': pos[2], 'posicao_idade_h': round(idade, 1)}


def _exc_prazo(add, c, t, ref, rota):
    """Atraso pela entrega agendada da ordem de coleta; sem agenda, pelos 600 km/dia."""
    lim, regua = prazo(c)
    nem_saiu = '' if c['saida'] else ' — e ainda nem saiu'
    if lim and t > lim:
        if regua == 'agenda':
            add('alta', 'Entrega agendada vencida', ref, rota,
                f"entrega agendada para {c['agenda']:%d/%m} (ordem {c['agenda_ordem']}) e a carga não chegou{nem_saiu}",
                _h(t, lim), c['embarcador'])
        else:
            add('media', 'Atrasando', ref, rota,
                f"previsão {_previsao(c) - BRT:%d/%m %H:%M} (600 km/dia, sem entrega agendada) + 20% de folga já passou",
                _h(t, lim), c['embarcador'])
        return
    eta = vai_atrasar(c, t)
    if eta:
        add('media', 'Vai atrasar', ref, rota,
            f"chegada estimada {eta - BRT:%d/%m %H:%M} (600 km/dia) passa da entrega agendada para "
            f"{c['agenda']:%d/%m} (ordem {c['agenda_ordem']}){nem_saiu}",
            None, c['embarcador'])


def _sinal_h(cur, c, t, cache):
    """Há quantas horas o veículo da carga posicionou pela última vez — a mais recente entre carreta e
    cavalo, nas duas fontes (3S e Insignia), até SINAL_JANELA_H para trás. None = nenhuma
    posição nessa janela. Lê as DUAS tabelas pelo índice (MAX por placa), não pela união da `fontes_gps`:
    a união sobre 60 dias custava 1,6 s por carga (48 s numa torre com 30 exceções, lab de 27/10)."""
    if c['id'] in cache:
        return cache[c['id']]
    if 'insignia' not in cache:
        cur.execute("SELECT to_regclass('insignia_posicoes') IS NOT NULL")
        cache['insignia'] = cur.fetchone()[0]
    ini, ult = t - timedelta(hours=SINAL_JANELA_H), None
    for p in (c['carreta'], c['cavalo']):
        if not p:
            continue
        cur.execute("SELECT MAX(data_posicao) FROM embarques_posicoes_historico "
                    "WHERE placa = ANY(%s) AND data_posicao BETWEEN %s AND %s", (pl.grafias(p), ini, t))
        achadas = [cur.fetchone()[0]]
        if cache['insignia']:
            cur.execute("SELECT MAX(em) FROM insignia_posicoes WHERE placa_chave = %s AND em BETWEEN %s AND %s",
                        (pl.mercosul(p), ini, t))
            achadas.append(cur.fetchone()[0])
        for a in achadas:
            if a and (ult is None or a > ult):
                ult = a
    cache[c['id']] = round(_h(t, ult), 1) if ult else None
    return cache[c['id']]


def excecoes(cur, t, cargas, ordens, frota_):
    ex = []

    alvo = {}
    sinais = {}
    rotas = {}

    def add(grav, tipo, ref, texto, por_que, idade_h, embarcador=None, sensor=False):
        e = {'gravidade': grav, 'tipo': tipo, 'ref': ref, 'texto': texto, 'por_que': por_que,
             'idade_h': round(idade_h, 1) if idade_h is not None else None,
             'embarcador': embarcador, 'sensor': sensor, 'carga_id': alvo.get('id'),
             'etapa': alvo.get('etapa'), 'sinal_h': None, 'sem_posicao': False}
        # o alerta de sensor já É sobre o sinal; nos outros, diz se o veículo está mudo
        if alvo.get('carga') and not sensor:
            s = _sinal_h(cur, alvo['carga'], t, sinais)
            e['sinal_h'] = s
            e['sem_posicao'] = s is None or s > SEM_POSICAO_H
        ex.append(e)

    for o in ordens:
        alvo.clear(); alvo.update(etapa='coleta')
        if o['tipo'] != 'Terceiro' and o['estado'] == 'vencida sem documento':
            add('alta', 'Coleta vencida sem documento', o['coleta'],
                f"{o['origem'] or '?'} → {o['destino'] or '?'}",
                f"limite {o['limite'] - BRT:%d/%m %H:%M} passou e nenhum documento foi emitido",
                _h(t, o['limite']), o['embarcador'])

    # só a nossa frota: a linha de terceiro livre aponta para a carga JÁ ENTREGUE
    pos_frota = {f['carga']: f for f in frota_['carretas'] if f['carga'] and f['grupo'] != 'terceiro'}
    for c in cargas:
        if c['etapa'] not in ATIVAS:
            continue
        ref, rota = c['numero'], f"{c['origem'] or '?'} → {c['destino'] or '?'}"
        alvo.clear(); alvo.update(id=c['id'], etapa=c['etapa'], carga=c)
        nf = c.get('nao_fechada')
        if nf:
            # o veículo já está em outra carga: atraso, parada e sinal desta não dizem mais nada — o que há para
            # fazer é encerrar (ou lançar o desengate). Uma linha só, no lugar das outras (30/11/26).
            mais = f" (+{nf['mais']} depois)" if nf['mais'] else ''
            quando = f"{nf['criado'] - BRT:%d/%m}"
            if c['etapa'] == 'Aberta':
                # nunca saiu: não há desengate a lançar — ou a viagem foi feita por outro conjunto, ou não aconteceu
                quem = f"a carreta {c['carreta']}" if nf['via'] == 'carreta' else f"o cavalo {c['cavalo']}"
                por_que = (f"{quem} já está na {nf['numero']} (desde {quando}){mais} e esta carga nunca saiu — "
                           f"confira se a viagem foi feita por outro conjunto ou se o manifesto caiu")
            elif nf['via'] == 'carreta':
                por_que = (f"a carreta {c['carreta']} já está na {nf['numero']} (desde {quando}){mais} — "
                           f"esta viagem ficou aberta: confira e encerre")
            else:
                por_que = (f"o cavalo {c['cavalo']} já saiu com outra carreta na {nf['numero']} (desde {quando}){mais} — "
                           f"a carreta {c['carreta'] or '?'} pode ter ficado sem o desengate lançado")
            add('media', 'Viagem não fechada', ref, rota, por_que, _h(t, nf['criado']), c['embarcador'])
            continue
        if c['etapa'] == 'Aberta':
            h = _h(t, c['criado'])
            if h is not None and h >= LIM_DOC_SEM_SAIDA_H:
                # VIAGEM LOCAL (EMBARQUES_ANCORA, 15/10/26 — C-2026-001221): origem e destino na mesma cidade não têm
                # "saída" a medir (o raio de 30 km cobre a cidade inteira); quem diz se andou é a chegada ao cliente.
                import embarques_ancora as _anc
                if _anc.ligado() and c['origem'] and _anc._sem_acento(c['origem']) == _anc._sem_acento(c['destino']):
                    add('baixa', 'Viagem local', ref, rota,
                        "origem e destino na mesma cidade: não há saída a medir — acompanhe pela chegada ao cliente",
                        h, c['embarcador'])
                else:
                    add('media', 'Documento sem saída', ref, rota,
                        f"carga existe há {_idade(h)} e o GPS não mostrou a saída", h, c['embarcador'])
            _exc_prazo(add, c, t, ref, rota)
        elif c['etapa'] == 'Em rota':
            _exc_prazo(add, c, t, ref, rota)
            f = pos_frota.get(ref)
            if f is None and c['tipo'] == 'Terceiro':
                f = _gps_terceiro(cur, c, t)
            if f and f['estado'] in ('parada fora', 'fora da rota') and f['lat'] is not None:
                # mesmo aparelho da posição (30/11/26): a linha da frota com `via` cavalo media a carreta muda
                placa_p = f.get('placa_gps') or (c['cavalo'] if f.get('via') == 'cavalo' and c['cavalo'] else c['carreta'])
                parada_h = _tempo_parado(cur, placa_p, t, janela_h=PARADA_JANELA_H,
                                         camada='placa_gps' in f or bool(f.get('camada')))
                ponta, d_dst = _ponta(c, f['lat'], f['lng'])
                hora_brt = (t - BRT).hour
                limite = LIM_PARADA_NOITE_H if (hora_brt >= 22 or hora_brt < 6) else LIM_PARADA_ESTRADA_H
                km_rota = f['km_rota'] if 'km_rota' in f else _km_da_rota(cur, c['id'], f['lat'], f['lng'], rotas)
                quanto = (f"mais de {_idade(PARADA_JANELA_H)}" if parada_h >= PARADA_JANELA_H - 0.01
                          else _idade(parada_h))
                if ponta == 'longe':
                    if km_rota is not None and km_rota > R_ROTA_KM and parada_h >= LIM_FORA_ROTA_H:
                        add('alta', 'Parada fora da rota', ref, rota,
                            f"parada há {quanto} a {km_rota:.0f} km da rota planejada ({d_dst:.0f} km do destino)",
                            parada_h, c['embarcador'])
                    elif parada_h >= limite:
                        add('alta', 'Parada longa no percurso', ref, rota,
                            f"parada há {quanto} no percurso, a {d_dst:.0f} km do destino",
                            parada_h, c['embarcador'])
            if f and f['estado'] == 'sem sinal':
                add('sensor', 'Rastreador sem sinal', f.get('placa_gps') or c['carreta'], f'{ref} em viagem',
                    (f"última posição há {_idade(f['posicao_idade_h'])}" if f['posicao_idade_h'] is not None
                     else "nenhuma posição registrada") + " — a viagem segue pelo documento",
                    f['posicao_idade_h'], sensor=True)
        elif c['etapa'] == 'No destino':
            h = _h(t, c['chegada'])
            s = _sinal_h(cur, c, t, sinais) if c['tipo'] == 'Terceiro' else None
            if c['tipo'] == 'Terceiro' and (s is None or s > SEM_POSICAO_H) and h is not None and h > SEM_POSICAO_H:
                # TERCEIRO MUDO NO DESTINO (30/11/26): o terceiro perde o sinal quase sempre que a GR encerra a
                # SM no destino — não é pendência de ninguém. Aviso explicado até o motor concluir (12 h mudo).
                mudo = f"há {_idade(s)}" if s is not None else 'nenhuma posição'
                # o que o robô faz depende da chave e de a carga ainda estar na janela dele: passou da conta, não promete
                mudo_h = float(os.getenv('EMBARQUES_TERCEIRO_MUDO_H', '0') or 0)
                if mudo_h and (s is not None and s <= mudo_h + 12):
                    depois = f"o robô conclui com {mudo_h:.0f} h sem posição"
                elif mudo_h:
                    depois = ("o robô não conseguiu concluir sozinho (último ponto fora do destino ou carga fora da "
                              "janela de revisão) — confira e encerre")
                else:
                    depois = "não é pendência da viagem"
                add('baixa', 'Terceiro sem posição no destino', ref, rota,
                    f"chegou {c['chegada'] - BRT:%d/%m %H:%M} e está sem posição ({mudo}) — o terceiro costuma "
                    f"perder o sinal quando a GR encerra a SM; {depois}", s, c['embarcador'])
            elif h is not None and h >= LIM_ESPERANDO_H:
                add('media', 'Esperando no cliente', ref, rota,
                    f"{_idade(h)} no destino sem conclusão", h, c['embarcador'])
        elif c['etapa'] == 'Desengatada':
            h = _h(t, c['desengate'] or c['atualizado'])
            if h is not None and h >= LIM_DESENGATADA_D * 24:
                add('media', 'Desengatada', ref, rota, f"sem cavalo há {_idade(h)}", h, c['embarcador'])
    # 'baixa' = viagem local (aviso, não problema). Gravidade fora da lista vai para o fim em vez de
    # derrubar a torre inteira (06/11/2026: KeyError 'baixa' deixou a tela vazia).
    ordem = {'alta': 0, 'media': 1, 'sensor': 2, 'baixa': 3}
    ex.sort(key=lambda e: (ordem.get(e['gravidade'], 9), -(e['idade_h'] or 0)))
    return ex


# ── relógios e próximas horas (só ao vivo) ──────────────────────────────────────────────────
def relogios(cur, t):
    cur.execute("SELECT MAX(data_posicao) FROM embarques_posicoes_historico WHERE data_posicao <= %s", (t,))
    gps = cur.fetchone()[0]
    # a Insignia tem relógio PRÓPRIO (17/12/26): somada à 3S num só, a queda da 3S — que rastreia a frota — ficaria
    # escondida atrás da Insignia falando
    insignia = None
    if fontes_gps._ativo(cur):
        cur.execute("SELECT MAX(em) FROM insignia_posicoes WHERE em <= %s", (t,))
        insignia = cur.fetchone()[0]
    doc = None
    cur.execute("SELECT to_regclass('embarques_programacao') IS NOT NULL")
    if cur.fetchone()[0]:
        cur.execute("SELECT MAX(ultima_vez) FROM embarques_programacao")
        doc = cur.fetchone()[0]
    cur.execute("""SELECT MAX(editado_em) FROM embarques_cargas_log
                    WHERE usuario_nome = 'Robo atemporal' AND editado_em <= %s""", (t,))
    motor = cur.fetchone()[0]

    def _r(x, verde_h, amarelo_h):
        h = _h(t, x)
        cor = 'cinza' if h is None else 'verde' if h <= verde_h else 'amarelo' if h <= amarelo_h else 'vermelho'
        return {'em': x.isoformat() if x else None, 'idade_h': round(h, 2) if h is not None else None, 'cor': cor}
    out = {'gps': _r(gps, 0.25, 2), 'documentos': _r(doc, 3, 8), 'motor': _r(motor, 3, 8)}
    if fontes_gps._ativo(cur):
        out['insignia'] = _r(insignia, 0.25, 2)
    return out


def proximas(cur, t, frota_):
    """PRÓXIMAS 12 h, não 'amanhã': a ordem é cadastrada no próprio dia, com prazo poucas horas
    à frente (1 a 7 h na base de 01-14/09) — 'amanhã' dava sempre 0 na simulação."""
    prev = [o for o in _ordens_proximas(cur, t) if o['tipo'] != 'Terceiro']
    livres = sum(1 for f in frota_['carretas'] if f['grupo'] == 'vazia' and f['estado'] != 'a caminho da coleta'
                 and not f.get('status_manual'))
    return {'horas': PROXIMAS_H, 'coletas_previstas': len(prev),
            'coletas_sem_carreta': sum(1 for o in prev if not o['carreta']), 'carretas_livres': livres}


# ── linha do tempo da frota (36 h, em blocos de 1 h) ───────────────────────────────────────
def _mov_por_hora(cur, chaves, ini, t):
    """{(placa, hora): maior velocidade} nas duas fontes, pela regra da última posição da frota
    (`_ultima_posicao_embarques`): a 3S manda, e a Insignia preenche a hora em que ela não falou — placa da 3S, só com
    o tapa-buraco ligado; placa fora dela, dentro do escopo. Lê as duas pelo índice, sem a união da `fontes_gps`."""
    mov = {}
    cur.execute("""SELECT placa, date_trunc('hour', data_posicao) h, MAX(velocidade)
                     FROM embarques_posicoes_historico
                    WHERE placa = ANY(%s) AND data_posicao >= %s AND data_posicao <= %s
                    GROUP BY 1, 2""", (sorted({g for p in chaves for g in pl.grafias(p)}), ini, t))
    for placa, h, vmax in cur.fetchall():
        k = (pl.mercosul(placa), h)                  # as duas grafias da mesma placa: vale a maior, não a última lida
        mov[k] = max(mov.get(k, 0.0), float(vmax or 0))
    if fontes_gps._ativo(cur):
        # quais placas a Insignia pode informar: uma vez por placa, não por ponto
        da_3s = f"EXISTS (SELECT 1 FROM embarques_veiculos_rastreio v WHERE {pl.sql_chave('v.placa')} = i.placa_chave)"
        aceita = fontes_gps._filtro_insignia('i') + (f' OR {da_3s}' if fontes_gps.buraco_ligado() else '')
        cur.execute(f"SELECT i.placa_chave FROM unnest(%s::text[]) AS i(placa_chave) WHERE {aceita}", (sorted(chaves),))
        aceitas = [r[0] for r in cur.fetchall()]
        cur.execute("""SELECT placa_chave, date_trunc('hour', em), MAX(velocidade) FROM insignia_posicoes
                        WHERE placa_chave = ANY(%s) AND em >= %s AND em <= %s GROUP BY 1, 2""", (aceitas, ini, t))
        for k, h, vmax in cur.fetchall():
            mov.setdefault((k, h), float(vmax or 0))
    return mov


def linha_do_tempo(cur, t, carretas, horas=36, rotulos=None):
    """Por carreta, um estado por hora: carregada (pelas DATAS das cargas) × movimento (GPS).
    Mesma separação do "agora": documento diz carregada/vazia, GPS diz rodando/parada.

    17/12/26: a posição segue a régua do cartão da frota — 3S + Insignia e, com a carreta calada, o CAVALO da carga.
    Antes lia só a 3S da carreta, e a mesma carreta estava "rodando · cavalo" no cartão e "sem sinal" aqui (20–27/10:
    24 casos em 29 instantes, todos pelo cavalo). Depois do desengate o cavalo não fala mais por ela."""
    ini = t - timedelta(hours=horas)
    placas_ = [p for p in carretas]
    if not placas_:
        return {'horas': horas, 'inicio': ini.isoformat(), 'linhas': []}
    grafias = sorted({g for p in placas_ for g in pl.grafias(p)})
    cur.execute("""SELECT carreta1_placa, data_saida_real, criado_em, no_local_desde, data_conclusao, cavalo_placa,
                          desengatada_em
                     FROM embarques_cargas
                    WHERE carreta1_placa = ANY(%s) AND NOT COALESCE(viagem_vazia, FALSE)
                      AND status <> 'Cancelada' AND criado_em <= %s
                      AND (data_conclusao IS NULL OR data_conclusao >= %s)""", (grafias, t, ini))
    janelas = {}
    for car, saida, criado, cheg, conc, cav, deseng in cur.fetchall():
        janelas.setdefault(pl.mercosul(car), []).append((saida or criado, cheg, conc or t, pl.mercosul(cav or ''), deseng))
    mov = _mov_por_hora(cur, set(placas_) | {j[3] for js in janelas.values() for j in js if j[3]}, ini, t)
    base_h = ini.replace(minute=0, second=0, microsecond=0)
    linhas = []
    for p in placas_:
        blocos, ultimo_sinal, cav_sinal = [], None, {}
        for i in range(horas + 1):
            h = base_h + timedelta(hours=i)
            v = mov.get((p, h))
            if v is not None:
                ultimo_sinal = h
            dentro = next((j for j in janelas.get(p, []) if j[0] <= h + timedelta(minutes=59) and h <= j[2]), None)
            sem_sinal = v is None and (ultimo_sinal is None or (h - ultimo_sinal).total_seconds() > GPS_ATUAL_H * 3600)
            if dentro and dentro[3] and not (dentro[4] and dentro[4] <= h):
                vc = mov.get((dentro[3], h))
                if vc is not None:
                    cav_sinal[dentro[3]] = h
                visto = cav_sinal.get(dentro[3])
                if sem_sinal and visto and (h - visto).total_seconds() <= GPS_ATUAL_H * 3600:
                    v, sem_sinal = vc, False
            if dentro and dentro[1] and dentro[1] <= h:
                b = 'cliente'
            elif dentro:
                # 'xc' = sem sinal COM carga: desenha igual ao 'x', mas não conta como hora sem
                # carga (a 1ª versão chamava de "sem carga 37 h" carreta carregada e muda)
                b = 'xc' if sem_sinal else ('carregada' if (v or 0) > PARADO_KMH else 'carregada_parada')
            else:
                b = 'x' if sem_sinal else ('vazia' if (v or 0) > PARADO_KMH else 'parada')
            blocos.append(b)
        # ociosas primeiro: horas seguidas sem carga no fim da linha
        ocio = 0
        for b in reversed(blocos):
            if b in ('parada', 'vazia', 'x'):
                ocio += 1
            else:
                break
        linhas.append({'carreta': (rotulos or {}).get(p, p), 'blocos': blocos, 'ocioso_h': ocio})
    linhas.sort(key=lambda l: -l['ocioso_h'])
    return {'horas': horas, 'inicio': base_h.isoformat(), 'linhas': linhas}


# ── produtividade do dia ───────────────────────────────────────────────────────────────────
def pontualidade(t, cargas):
    """Chegadas do dia × entrega agendada da ordem de coleta: chegou até o fim do dia agendado?"""
    ini, fim = _dia_brt(t)
    chegaram = [c for c in cargas if c['chegada'] and ini <= c['chegada'] < fim and c['chegada'] <= t]
    com = [c for c in chegaram if c.get('agenda')]
    atras = [c for c in com if c['chegada'] > fim_da_agenda(c['agenda'])]
    return {'chegaram': len(chegaram), 'com_agenda': len(com), 'no_prazo': len(com) - len(atras),
            'atrasadas': len(atras),
            'lista_atrasadas': [{'carga': c['numero'], 'carga_id': c['id'], 'agenda': c['agenda'].isoformat(),
                                 'chegada': c['chegada'].isoformat(), 'ordem': c['agenda_ordem']} for c in atras]}


def produtividade(cur, t, ordens, frota_):
    """O que já tem lastro: coletas por embarcador, entregas e km ROTEIRIZADO (100% das viagens).
    Km RASTREADO e margem do agregado entram pela mesma função da tela / pelo BI — não por
    `embarques_cargas_rastreio_kpi` (gate de 25/09)."""
    ini, fim = _dia_brt(t)
    emb = {}
    for o in ordens:
        if o['tipo'] == 'Terceiro':
            continue
        e = (o['embarcador'] or '—').lower()
        d = emb.setdefault(e, {'coletas': 0, 'atendidas': 0, 'vencidas': 0, 'ordens': []})
        d['coletas'] += 1
        d['ordens'].append({'coleta': o['coleta'], 'origem': o['origem'], 'destino': o['destino'],
                            'limite': o['limite'].isoformat() if o['limite'] else None,
                            'estado': o['estado'], 'carga': o['carga_numero'],
                            'cavalo': o['cavalo'], 'carreta': o['carreta']})
        d['atendidas'] += o['estado'] in ('carga', 'documento emitido')
        d['vencidas'] += o['estado'] == 'vencida sem documento'
    cur.execute("""SELECT COALESCE(viagem_vazia, FALSE), COUNT(*), COALESCE(SUM(distancia_planejada_km), 0)
                     FROM embarques_cargas
                    WHERE status = 'Entregue' AND data_conclusao >= %s AND data_conclusao < %s
                      AND data_conclusao <= %s
                    GROUP BY 1""", (ini, fim, t))
    km = {'carregado': 0.0, 'vazio': 0.0, 'viagens': 0, 'pernas_vazias': 0}
    for vz, n, s in cur.fetchall():
        if vz:
            km['vazio'], km['pernas_vazias'] = float(s), n
        else:
            km['carregado'], km['viagens'] = float(s), n
    nossas = [f for f in frota_['carretas'] if f['grupo'] != 'terceiro']   # % da NOSSA frota
    tot = len(nossas) or 1
    tempo = Counter(f['grupo'] + ':' + f['estado'] for f in nossas)
    return {'embarcadores': [{'nome': k, **v} for k, v in sorted(emb.items())],
            'km_roteirizado_entregues': km,
            'frota_agora_pct': {k: round(100 * v / tot) for k, v in tempo.items()}}


# ── busca (14/12/26) ────────────────────────────────────────────────────────────────────────
# Pedido do Gabriel: o operacional lê uma placa na planilha e pergunta "onde está?". A tela procura primeiro no que
# já carregou (baldes); esta consulta cobre o que NÃO está nos baldes — cavalo (a frota é por carreta), terceiro,
# carreta sem carga há 30 dias, placa sem carga nenhuma — e diz por quê. Só leitura.
BUSCA_DIAS = 180               # quanto olhar para trás nas cargas
BUSCA_GPS_H = 24 * 30          # última posição até 30 dias


def buscar(cur, q, t, limite=8):
    """Veículos que casam com `q` — placa inteira (as duas grafias), pedaço de placa (≥ 3 caracteres, com dígito)
    ou nome do motorista. Cada um com a última carga, a última posição, o pátio e o motivo de não estar na frota."""
    q = (q or '').strip()
    s = pl.limpar(q)
    if len(s) < 3:
        return []
    limpa = lambda col: f"upper(regexp_replace(coalesce({col}, ''), '[^A-Za-z0-9]', '', 'g'))"
    por_placa = any(ch.isdigit() for ch in s)
    if por_placa and len(s) == 7:
        cond, args = (f"({pl.sql_chave(limpa('c.carreta1_placa'))} = %s OR {pl.sql_chave(limpa('c.cavalo_placa'))} = %s)",
                      [pl.mercosul(s)] * 2)
    elif por_placa:
        cond, args = f"({limpa('c.carreta1_placa')} LIKE %s OR {limpa('c.cavalo_placa')} LIKE %s)", [f'%{s}%'] * 2
    else:
        cond, args = "c.motorista_nome ILIKE %s", [f'%{q}%']
    cur.execute(f"""
        SELECT c.id, c.numero, c.status, c.tipo_operacao, c.criado_em, c.data_conclusao, c.carreta1_placa, c.cavalo_placa,
               c.motorista_nome, c.origem_cidade,
               (SELECT d.cidade FROM embarques_cargas_destinos d WHERE d.carga_id = c.id ORDER BY d.ordem DESC LIMIT 1),
               c.cliente_nome
          FROM embarques_cargas c
         WHERE {cond} AND c.status <> 'Cancelada' AND NOT COALESCE(c.viagem_vazia, FALSE)
           AND c.criado_em BETWEEN %s AND %s
         ORDER BY c.criado_em DESC LIMIT 300""", args + [t - timedelta(days=BUSCA_DIAS), t])
    cols = ('id', 'numero', 'status', 'tipo', 'criado', 'conclusao', 'carreta', 'cavalo', 'motorista', 'origem', 'destino',
            'cliente')
    alvo = pl.mercosul(s) if por_placa and len(s) == 7 else None
    veiculos, motoristas = {}, set()                        # chave Mercosul → (placa, papel, última carga)
    for r in cur.fetchall():
        c = dict(zip(cols, r))
        if not por_placa:                                   # o motorista: só onde ele está AGORA (a carga mais recente)
            m = (c['motorista'] or '').strip().upper()
            if m in motoristas:
                continue
            motoristas.add(m)
        if por_placa:
            casou = [(p, papel) for p, papel in ((c['carreta'], 'carreta'), (c['cavalo'], 'cavalo'))
                     if p and (pl.mercosul(p) == alvo if alvo else s in pl.limpar(p))]
        else:                                               # pelo motorista: o conjunto da carga mais recente dele
            casou = [(c['carreta'] or c['cavalo'], 'carreta' if c['carreta'] else 'cavalo')]
        for p, papel in casou:
            k = pl.mercosul(p)
            if k and k not in veiculos:
                veiculos[k] = (pl.limpar(p), papel, c)
        if len(veiculos) >= limite:
            break
    if alvo and alvo not in veiculos:                      # placa sem carga: ainda pode ter GPS
        veiculos[alvo] = (s, None, None)
    patios = _patios(cur)
    out = []
    for k, (placa, papel, c) in list(veiculos.items())[:limite]:
        pos = _ultima_posicao_embarques(cur, placa, t, janela_h=BUSCA_GPS_H)
        via = placa
        if papel == 'cavalo' and c and c['carreta'] and c['status'] in ATIVAS:
            # o rastreador do agregado costuma estar na CARRETA: com a carga aberta, vale a posição mais nova das duas
            pc = _ultima_posicao_embarques(cur, c['carreta'], t, janela_h=BUSCA_GPS_H)
            if pc and (pos is None or pc[0] > pos[0]):
                pos, via = pc, pl.limpar(c['carreta'])
        patio = _patio_de(pos[1], pos[2], patios) if pos else None
        if c is None:
            motivo = 'nenhuma carga com esta placa em 180 dias' + ('' if pos else ' e nenhuma posição em 30 dias')
        elif papel == 'cavalo':
            motivo = (f"é cavalo — a frota da Torre é por carreta; na última carga ele puxava a {c['carreta']}"
                      if c['carreta'] else 'é cavalo (truck) — a frota da Torre é por carreta')
        elif c['tipo'] == 'Terceiro':
            motivo = f'terceiro — a Torre só o mostra em viagem e até {TERCEIRO_LIVRE_H:.0f} h depois da entrega'
        elif c['criado'] < t - timedelta(days=30):
            motivo = 'sem carga há mais de 30 dias — a frota da Torre olha os últimos 30'
        else:
            motivo = None                                   # deveria estar nos baldes (a tela confere)
        out.append({
            'placa': placa, 'chave': k, 'papel': papel, 'motivo': motivo,
            'carga': None if c is None else {
                'id': c['id'], 'numero': c['numero'], 'status': c['status'], 'tipo': c['tipo'],
                'motorista': c['motorista'], 'carreta': c['carreta'], 'cavalo': c['cavalo'], 'cliente': c['cliente'],
                'rota': f"{c['origem'] or '?'} → {c['destino'] or '?'}",
                'criado': c['criado'].isoformat() if c['criado'] else None,
                'conclusao': c['conclusao'].isoformat() if c['conclusao'] else None},
            'posicao': None if pos is None else {
                'em': pos[0].isoformat(), 'idade_h': round(_h(t, pos[0]), 1), 'lat': pos[1], 'lng': pos[2],
                'velocidade': pos[3], 'cidade': _cidade_pos(cur, pos), 'patio': patio, 'oficina': _oficina_de(pos),
                'via': via, 'fonte': pos[6]}})
    return out


# ── aba Frota completa (14/12/26) ──────────────────────────────────────────────────────────
# A Torre mostra a frota POR EXCEÇÃO (baldes): quem não cai em nenhum some da tela. O operacional trabalha
# numa planilha que é um CADASTRO — toda carreta e todo cavalo, sempre, na mesma ordem (o Ctrl+F de sexta,
# 12/12, numa carreta que nem estava nos baldes). Esta aba é essa lista, com os dados do painel. Nasceu só com CARRETA
# (14/12/26); em 17/12/26 o operacional pediu os cavalos e trucks da Rizza: carregado = uma linha com cavalo + carreta,
# livre = uma linha para cada um. O que tinha ficado estranho era misturar tudo na mesma tabela — a tela separa por seção.
COMPLETA_CARGA_D = 180      # carreta/cavalo da Rizza com carga nesse tempo entra na lista
COMPLETA_GPS_D = 30         # do cadastro, sem carga nesse tempo: entra se posicionou nesses dias (vendido não posiciona)


def _cadastro_rizza(cur):
    """{chave: 'Carreta'} das carretas da Rizza no cache do cadastro do SSW (`pgr_cadastro_veiculos`,
    que o server.py renova a cada 12 h). O cache não guarda o `disponivel` do SSW: quem decide se o veículo ainda
    roda é o GPS (`_grafia_gps`)."""
    cur.execute("SELECT to_regclass('pgr_cadastro_veiculos') IS NOT NULL")
    if not cur.fetchone()[0]:
        return {}
    cur.execute("SELECT placa_norm, tipo FROM pgr_cadastro_veiculos "
                "WHERE eh_rizza AND tipo = 'Carreta'")
    return {pl.mercosul(p): tp for p, tp in cur.fetchall() if pl.mercosul(p)}


def _grafia_gps(cur, chave, t, dias):
    """A placa como o rastreador a escreve, se ela posicionou nos `dias`; None = não posicionou.
    A chave do cadastro é Mercosul convertida — pode ser uma placa que não existe (GZQ3A80 para a GZQ3080)."""
    cur.execute("""SELECT placa FROM embarques_posicoes_historico
                    WHERE placa = ANY(%s) AND data_posicao BETWEEN %s AND %s
                    ORDER BY data_posicao DESC LIMIT 1""", (pl.grafias(chave), t - timedelta(days=dias), t))
    r = cur.fetchone()
    if r:
        return r[0]
    pi, _ = _ultima_insignia(cur, chave, t, dias * 24)
    return chave if pi else None


def _ufs(cur, cidades):
    """{cidade: UF} da origem da ordem de coleta, que vem sem UF: o município de nome único no IBGE; com homônimo, a UF
    que as cargas já usaram para essa cidade. Sem prova, fica sem UF (não se adivinha)."""
    norm = {c: geocoding.normalizar_cidade(c) for c in cidades if c}
    if not norm:
        return {}
    alvo = sorted(set(norm.values()))
    cur.execute("""SELECT upper(cidade_normalizada), MIN(uf) FROM municipios_ibge WHERE upper(cidade_normalizada) = ANY(%s)
                    GROUP BY 1 HAVING COUNT(DISTINCT uf) = 1""", ([a.upper() for a in alvo],))
    ufs = dict(cur.fetchall())
    if len(ufs) < len(alvo):
        cur.execute("""SELECT origem_cidade, origem_uf, COUNT(*) FROM embarques_cargas
                        WHERE origem_cidade IS NOT NULL AND origem_uf IS NOT NULL GROUP BY 1, 2 ORDER BY 3 DESC""")
        for c, uf, _ in cur.fetchall():
            ufs.setdefault(geocoding.normalizar_cidade(c).upper(), uf)
    return {c: ufs[n.upper()] for c, n in norm.items() if n.upper() in ufs}


def _cavalos_rizza(cur, t):
    """{chave: (placa, 'Cavalo' | 'Truck')} da Rizza em uso: carga ou posição nos últimos COMPLETA_GPS_D dias.
    Quem diz que é da Rizza é a CARGA mais recente dele (o dono vem do cadastro cru, na hora do lançamento), e não o
    cache `pgr_cadastro_veiculos`: lá a chave é a placa convertida e a antiga da Rizza colide com a Mercosul real de
    outro dono — o cache sozinho perdia 9 dos 17 cavalos e trucks (medido em 17/12/26). O cache
    só acrescenta o que nunca puxou carga e posiciona."""
    cur.execute(f"""SELECT DISTINCT ON (k) k, c.cavalo_placa, c.cavalo_eh_rizza, c.cavalo_tipo, c.criado_em
                      FROM (SELECT {_CHAVE_CAVALO} AS k, c.* FROM embarques_cargas c
                             WHERE c.cavalo_placa IS NOT NULL AND c.cavalo_placa <> '' AND c.status <> 'Cancelada'
                               AND NOT COALESCE(c.viagem_vazia, FALSE) AND c.criado_em BETWEEN %s AND %s) c
                     ORDER BY k, c.criado_em DESC""", (t - timedelta(days=COMPLETA_CARGA_D), t))
    out, vistos = {}, set()
    for k, placa, rizza, tipo, criado in cur.fetchall():
        vistos.add(k)
        if rizza and (criado >= t - timedelta(days=COMPLETA_GPS_D) or _grafia_gps(cur, k, t, COMPLETA_GPS_D)):
            out[k] = (pl.limpar(placa), 'Truck' if tipo == 'Truck' else 'Cavalo')
    cur.execute("SELECT to_regclass('pgr_cadastro_veiculos') IS NOT NULL")
    if cur.fetchone()[0]:
        cur.execute("SELECT placa_norm, tipo FROM pgr_cadastro_veiculos WHERE eh_rizza AND tipo IN ('Cavalo', 'Truck')")
        for p, tipo in cur.fetchall():
            k = pl.mercosul(p)
            g = _grafia_gps(cur, k, t, COMPLETA_GPS_D) if k and k not in vistos else None
            if g:
                out[k] = (pl.limpar(g), tipo)
    return out


# ── sem GPS: onde a GR viu o veículo parado pela última vez (17/12/26) ─────────────────────────────────────────────
# A Insignia guarda 30 dias de PARADAS mesmo do veículo que não posiciona: um truck da frota ficava "sem GPS" havia dias, e a
# parada dizia onde ele estava dois dias antes. Só INFORMA: balde, situação e motor não leem isto.
PARADA_DIAS = 30
PARADA_CIDADE_KM = 15.0        # "3.69 KM E DE <município>": até aqui conta como a cidade, inclusive no filtro
_RE_REF_GR = re.compile(r'^\s*([\d.,]+)\s*KM\s+[A-Z ]+?\s+DE\s+(.+?)\s*,\s*([A-Z]{2})\b')


def _ultimas_paradas(cur, t, chaves):
    """{chave: {'em', 'local', 'cidade', 'uf'}} da última parada de cada placa. O texto da GR tem dois formatos
    (`fontes_gps.cidade_da_parada`): endereço, que diz a cidade; e "N km de REFERÊNCIA, UF", em que a referência pode ser um
    município ou um posto — aí só o estado é certo, e `cidade` fica None."""
    chaves = sorted({k for k in chaves if k})
    cur.execute("SELECT to_regclass('insignia_paradas') IS NOT NULL")
    if not chaves or not cur.fetchone()[0]:
        return {}
    cur.execute("""SELECT DISTINCT ON (placa_chave) placa_chave, LEAST(COALESCE(fim, inicio), %s), COALESCE(local_fim, local_inicio)
                     FROM insignia_paradas WHERE placa_chave = ANY(%s) AND inicio BETWEEN %s AND %s
                    ORDER BY placa_chave, COALESCE(fim, inicio) DESC""", (t, chaves, t - timedelta(days=PARADA_DIAS), t))
    lidas = {}
    for k, em, txt in cur.fetchall():
        m = _RE_REF_GR.match(geocoding.normalizar_cidade(txt or '').upper())
        end = None if m else fontes_gps.cidade_da_parada(txt)
        if m:
            lidas[k] = (em, m[2].strip(), m[3], float(m[1].replace(',', '.')))
        elif end:
            lidas[k] = (em, end[0], end[1], 0.0)
    if not lidas:
        return {}
    cur.execute("SELECT upper(cidade_normalizada), uf, cidade FROM municipios_ibge WHERE upper(cidade_normalizada) = ANY(%s)",
                (sorted({n for v in lidas.values() for n in (v[1].upper(), v[1].upper().split(' - ')[-1])}),))
    munic = {(a, b): c for a, b, c in cur.fetchall()}
    out = {}
    for k, (em, nome, uf, km) in lidas.items():
        cid = munic.get((nome.upper(), uf)) or munic.get((nome.upper().split(' - ')[-1], uf))      # "MS TRAC - UBERLANDIA"
        perto = cid and km <= PARADA_CIDADE_KM
        out[k] = {'em': em, 'uf': uf, 'cidade': f'{cid}/{uf}' if perto else None,
                  'local': f'{cid}/{uf}' if perto else f"{f'{km:.1f}'.replace('.', ',')} km de {(cid or nome.title())}/{uf}" if km else f'{nome.title()}/{uf}'}
    return out


def _sem_gps_pela_parada(cur, t, veiculos):
    """Põe `parada` na linha sem posição atual cujo cavalo/truck tem parada da GR MAIS NOVA que a posição mostrada."""
    alvo = [l for l in veiculos if l['cavalo'] and (l['posicao_idade_h'] is None or l['posicao_idade_h'] > GPS_ATUAL_H)]
    paradas = _ultimas_paradas(cur, t, {pl.mercosul(l['cavalo']) for l in alvo})
    for l in alvo:
        p = paradas.get(pl.mercosul(l['cavalo']))
        idade = _h(t, p['em']) if p else None
        if p and (l['posicao_idade_h'] is None or idade < l['posicao_idade_h']):
            l['parada'] = {'local': p['local'], 'cidade': p['cidade'], 'uf': p['uf'], 'idade_h': round(idade, 1)}


# ── em que pé está a viagem (17/12/26, pedido do Gabriel: uma barrinha na rota) ────────────────────────────────────
R_PROGRESSO_KM = 50.0          # mais longe que isso da rota planejada: foi por outro caminho, e o ponto mais perto engana
_ROTAS = {}                    # carga_id → (md5 da polyline, pontos, km acumulado): a rota é pesada e quase nunca muda
_ROTAS_MAX = 300


def _rotas_medidas(cur, ids):
    """{carga_id: (pontos, km acumulado até cada ponto)} das rotas planejadas; só lê e decodifica a que mudou."""
    import math
    import ors_client
    cur.execute("SELECT id, md5(rota_planejada_polyline) FROM embarques_cargas WHERE id = ANY(%s) "
                "AND rota_planejada_polyline IS NOT NULL", (list(ids),))
    atuais = dict(cur.fetchall())
    faltam = [i for i, h in atuais.items() if _ROTAS.get(i, (None,))[0] != h]
    if faltam:
        if len(_ROTAS) + len(faltam) > _ROTAS_MAX:
            _ROTAS.clear()
            faltam = list(atuais)
        cur.execute("SELECT id, rota_planejada_polyline FROM embarques_cargas WHERE id = ANY(%s)", (faltam,))
        for i, poly in cur.fetchall():
            try:
                pts = ors_client.decodificar_polyline(poly)
            except Exception:
                pts = []
            acum = [0.0]
            for a, b in zip(pts, pts[1:]):
                acum.append(acum[-1] + math.hypot((b[0] - a[0]) * 110.57,
                                                  (b[1] - a[1]) * 111.32 * math.cos(math.radians(b[0]))))
            _ROTAS[i] = (atuais[i], pts, acum)
    return {i: _ROTAS[i][1:] for i in atuais if i in _ROTAS and _ROTAS[i][2][-1] > 0}


def _progresso(l, c, rota):
    """{'pct', 'faltam_km', 'base'} da viagem atual. 'rota' = quanto da ESTRADA planejada ficou para trás (o ponto da rota
    mais perto do veículo); longe dela, 'reta' = origem × destino em linha reta, aproximado. Quem manda nas pontas é a
    etapa: não saiu = 0; chegou = 100, mesmo que já tenha ido buscar a próxima carga."""
    import math
    if c['etapa'] == 'Aberta':
        return {'pct': 0, 'faltam_km': round(float(c['km_plan'])) if c['km_plan'] else None, 'base': 'origem'}
    if c['etapa'] == 'No destino':
        return {'pct': 100, 'faltam_km': 0, 'base': 'destino'}
    if l['lat'] is None:
        return None
    frac, base = None, 'rota'
    if rota:
        pts, acum = rota
        k = math.cos(math.radians(l['lat']))
        perto, i = min((math.hypot((p[0] - l['lat']) * 110.57, (p[1] - l['lng']) * 111.32 * k), i) for i, p in enumerate(pts))
        if perto <= R_PROGRESSO_KM:
            frac = acum[i] / acum[-1]
    if frac is None:
        d_org = geocoding.km_entre(l['lat'], l['lng'], c['olat'], c['olng'])
        d_dst = geocoding.km_entre(l['lat'], l['lng'], c['dlat'], c['dlng'])
        if d_org is None or d_dst is None or d_org + d_dst <= 0:
            return None
        frac, base = d_org / (d_org + d_dst), 'reta'
    pct = min(99, max(1, round(100 * frac)))            # 0 e 100 são da etapa: em rota nunca "ainda não saiu" nem "chegou"
    return {'pct': pct, 'faltam_km': round(float(c['km_plan']) * (1 - frac)) if c['km_plan'] else None, 'base': base}


def _motores(cur, t, cargas, ordens, carretas):
    """As linhas dos cavalos e trucks da Rizza (17/12/26, pedido do operacional). Uma linha por CONJUNTO: carregado, o
    cavalo aparece na linha da carreta; livre, carreta e cavalo têm cada um a sua. O truck não tem carreta e tem sempre a
    dele. Também completa o cavalo e o motorista da carreta que está indo coletar, pela ordem de coleta."""
    for l in carretas:
        if l['estado'] == 'desengatada':            # sem cavalo: o que a levou já está em outra linha
            l['cavalo'] = l['motorista'] = None
    engatados = {pl.mercosul(l['cavalo']) for l in carretas if l['cavalo']}
    com_coleta = {}
    for o in ordens:
        if o['estado'] == 'aguardando manifesto' and o['cavalo']:
            com_coleta[pl.mercosul(o['cavalo'])] = o
    indo = {l['chave']: l for l in carretas if l['estado'] == 'a caminho da coleta'}
    for k, o in com_coleta.items():
        l = indo.get(pl.mercosul(o['carreta'] or ''))
        if l and k not in engatados:                # cavalo ainda em outra viagem: a ordem é para depois
            l['cavalo'], l['motorista'] = pl.limpar(o['cavalo']), o['motorista']
            engatados.add(k)
    ativa = {pl.mercosul(c['cavalo']): c for c in cargas
             if c['cavalo'] and c['etapa'] in ATIVAS and c['etapa'] != 'Desengatada' and not c['nao_fechada']}
    patios, rotas, linhas = _patios(cur), {}, []
    for k, (placa, veiculo) in sorted(_cavalos_rizza(cur, t).items()):
        if k in engatados:
            continue
        o = com_coleta.get(k)
        l = _linha(cur, t, k, placa, ativa.get(k), o, patios, rotas, veiculo)
        if o and l['estado'] == 'a caminho da coleta':
            l['motorista'] = o['motorista']
        linhas.append(l)
    _livres_detalhe(cur, t, linhas, [], papel='cavalo')
    for l in linhas:
        l['balde_auto'] = l['balde']
        if l['status_manual']:
            l['balde'] = 'status'
    return linhas


def _junta_programados(veiculos):
    """O veículo vazio com ordem de coleta marcada mostra o motorista e as placas DA ORDEM (17/12/26, pedido do operacional:
    parar de anotar à parte quem vai). Cavalo e carreta livres da mesma ordem viram UMA linha, a da carreta; em `par` vai
    onde o cavalo está e a anotação dele, que sumiriam junto com a linha. `programado` = o conjunto é o da ordem, ainda não
    engatado: a posição continua sendo a do veículo da linha. O que tem status manual fica com a linha dele."""
    em_viagem = {pl.mercosul(l['cavalo']): l['carga'] for l in veiculos
                 if l['grupo'] == 'carregada' and l['cavalo'] and l['estado'] != 'desengatada'}
    marcados = [l for l in veiculos if l['grupo'] == 'vazia' and l.get('proxima_coleta')]
    da_ordem = {}
    for l in marcados:
        p = l['proxima_coleta']
        if l['veiculo'] == 'Carreta':
            da_ordem[p['coleta']] = l
            if not l['cavalo'] and p['cavalo']:
                l['cavalo'], l['motorista'], l['programado'] = p['cavalo'], p['motorista'], True
                l['tipo'] = _tipo_ordem(p)
                l['cavalo_em_viagem'] = em_viagem.get(pl.mercosul(p['cavalo']))
        elif not l['motorista']:
            l['motorista'], l['carreta'], l['programado'] = p['motorista'], p['carreta'] or None, True
    juntos = set()
    for l in marcados:
        par = da_ordem.get(l['proxima_coleta']['coleta'])
        if (l['veiculo'] == 'Carreta' or not par or l['status_manual'] or par['status_manual']
                or pl.mercosul(par['cavalo'] or '') != l['chave']):
            continue
        par['par'] = {x: l.get(x) for x in ('placa', 'cidade', 'cidade_ultima', 'no_patio', 'patio', 'oficina', 'parada',
                                            'posicao_idade_h', 'anotacao')}
        juntos.add(l['chave'])
    return [l for l in veiculos if l['veiculo'] == 'Carreta' or l['chave'] not in juntos]


def frota_completa(cur, dia=None, agora=None):
    """A aba Veículos Rizza: TODAS as carretas, cavalos e trucks da Rizza, com a mesma régua da Torre. Carreta: a que rodou
    carga nos últimos COMPLETA_CARGA_D dias, mais a do cadastro do SSW que posicionou nos últimos COMPLETA_GPS_D (a parada
    no pátio há 40 dias). Cavalo e truck: `_motores`. Vínculo: Frota até um agregado engatar."""
    t, retrato = _instante(dia, agora)
    cargas = _cargas(cur, t, retrato)
    _marcar_nao_fechadas(cur, t, cargas)
    ordens = _ordens_do_dia(cur, t)
    cad = _cadastro_rizza(cur)
    cur.execute("""SELECT carreta1_placa, MAX(criado_em) FROM embarques_cargas
                    WHERE carreta1_placa IS NOT NULL AND carreta1_placa <> '' AND carreta1_eh_rizza
                      AND status <> 'Cancelada' AND NOT COALESCE(viagem_vazia, FALSE) AND criado_em BETWEEN %s AND %s
                    GROUP BY 1 ORDER BY 2 DESC""", (t - timedelta(days=COMPLETA_CARGA_D), t))
    extras = [r[0] for r in cur.fetchall()]
    vistas = {pl.mercosul(e) for e in extras}
    for k, tp in cad.items():
        if k not in vistas:
            g = _grafia_gps(cur, k, t, COMPLETA_GPS_D)
            if g:
                extras.append(g)
    fr = frota(cur, t, cargas, ordens, extras=extras)
    carretas = [l for l in fr['carretas'] if l['grupo'] != 'terceiro']
    veiculos = carretas + _motores(cur, t, cargas, ordens, carretas)
    # 17/12/26 (Gabriel): por enquanto esta lista NÃO tem "Precisa olhar" — o operacional está começando a usar, vamos aos
    # poucos. O veículo fica em Trabalhando com a situação comum; a aba Torre segue com o balde e os alertas.
    for l in veiculos:
        for campo in ('balde', 'balde_auto'):
            if l[campo] == 'olhar':
                l[campo] = 'trabalhando'
    carga = {c['id']: c for c in cargas}
    rotas = _rotas_medidas(cur, {l['carga_id'] for l in veiculos if l['carga_id'] in carga and carga[l['carga_id']]['etapa'] not in ('Aberta', 'No destino')})
    por_carreta, por_cavalo = _proximas_coletas(cur, t, 'carreta'), _proximas_coletas(cur, t, 'cavalo')
    for l in veiculos:
        if l['grupo'] == 'carregada' and l['carga_id'] in carga:
            l['proxima_coleta'] = _proximo_embarque(l, carga[l['carga_id']], por_carreta, por_cavalo)
            l['progresso'] = _progresso(l, carga[l['carga_id']], rotas.get(l['carga_id']))
    da_ordem = [l['proxima_coleta'][x] for l in veiculos if l.get('proxima_coleta') for x in ('cavalo', 'carreta')]
    ssw = _placas_da_carga(cur, da_ordem + [l['cavalo'] for l in veiculos if l['estado'] == 'a caminho da coleta'])
    for l in veiculos:
        p = l.get('proxima_coleta') or {}
        for x in ('cavalo', 'carreta', 'outra_carreta'):
            if p.get(x):
                p[x] = ssw.get(pl.mercosul(p[x]), p[x])
        if l['estado'] == 'a caminho da coleta' and l['cavalo']:
            l['cavalo'] = ssw.get(pl.mercosul(l['cavalo']), l['cavalo'])
    _sem_gps_pela_parada(cur, t, veiculos)
    veiculos = _junta_programados(veiculos)         # depois da posição: o cavalo da ordem não empresta o GPS dele à carreta
    ufs = _ufs(cur, {l['proxima_coleta']['origem'] for l in veiculos if l.get('proxima_coleta')})
    for l in veiculos:
        if l.get('proxima_coleta'):
            l['proxima_coleta']['origem'] = _cidade_uf(l['proxima_coleta']['origem'], ufs.get(l['proxima_coleta']['origem']))
    return {'modo': 'retrato' if retrato else 'ao_vivo', 'dia': ((t - BRT).date()).isoformat(),
            'instante': t.isoformat(), 'cadastro': bool(cad), 'veiculos': veiculos,
            'status_opcoes': {k: list(v) for k, v in STATUS_POR_VEICULO.items()},
            **({} if retrato else {'relogios': relogios(cur, t)})}


# ── status manual da carreta (14/12/26, pedido do Gabriel) ─────────────────────────────────────────────────
# O operacional marca o que o GPS e o SSW não sabem: a carreta em manutenção, desengatada no pátio, com carga no
# armazém. O status NÃO trava a Torre: fica por cima até aparecer prova de que mudou — a carreta se afastou mais de
# STATUS_RAIO_KM do ponto onde foi marcada, ou entrou numa carga nova — e aí sai sozinho; o histórico fica (a tabela
# só recebe linhas). Enquanto vale, a carreta fica no balde "Status manual" (15/12/26). A lista cresce aqui (eles ainda estão vendo).
STATUS_MANUAIS = ('Manutenção', 'Desengatada no pátio', 'Carga no armazém')
# o que faz sentido marcar em cada veículo (17/12/26): quem desengata no pátio é a carreta
STATUS_POR_VEICULO = {'Carreta': STATUS_MANUAIS, 'Cavalo': ('Manutenção',), 'Truck': ('Manutenção', 'Carga no armazém')}
STATUS_RAIO_KM = 2.0           # manobra no pátio e o GPS pulando parado não derrubam; ir embora derruba
STATUS_OBS_MAX = 200
DDL_STATUS = """
CREATE TABLE IF NOT EXISTS torre_status (
    id      BIGSERIAL PRIMARY KEY,
    chave   VARCHAR(10) NOT NULL,
    placa   VARCHAR(10) NOT NULL,
    status  VARCHAR(40) NOT NULL DEFAULT '',
    obs     VARCHAR(200) NOT NULL DEFAULT '',
    por     VARCHAR(120),
    em      TIMESTAMP NOT NULL DEFAULT (now() AT TIME ZONE 'UTC'),
    lat     NUMERIC(10,7),
    lng     NUMERIC(10,7)
);
CREATE INDEX IF NOT EXISTS ix_torre_status_chave_em ON torre_status (chave, em DESC);
"""


def marcar_status(cur, placa, status, obs, por, agora=None):
    """Grava o status ('' = tirar) com o ponto da carreta AGORA — é dele que se mede o "se afastou". Sem posição
    atual (até GPS_ATUAL_H), grava sem ponto: aí só a carga nova ou a mão tiram o status. `agora` só para a base de
    lab congelada (TORRE_AGORA) — em produção é o relógio."""
    placa = pl.limpar(placa)
    if not re.fullmatch(r'[A-Z]{3}[0-9][A-Z0-9][0-9]{2}', placa or ''):
        raise ValueError('placa inválida')
    status = (status or '').strip()
    if status and status not in STATUS_MANUAIS:
        raise ValueError('status inválido')
    obs = (obs or '').strip()[:STATUS_OBS_MAX] if status else ''
    ddl_seguro.garantir(cur, DDL_STATUS)
    agora = agora or datetime.utcnow()
    pos = _ultima_posicao_embarques(cur, placa, agora, janela_h=GPS_ATUAL_H) if status else None
    cur.execute("""INSERT INTO torre_status (chave, placa, status, obs, por, em, lat, lng) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                   RETURNING em""", (pl.mercosul(placa), placa, status, obs, por, agora,
                                     pos[1] if pos else None, pos[2] if pos else None))
    em = cur.fetchone()[0]
    return {'chave': pl.mercosul(placa), 'status': status, 'obs': obs, 'por': por, 'em': em.isoformat()}


def _saiu_em(cur, placa, lat, lng, de, ate, raio=STATUS_RAIO_KM):
    """Quando a placa se afastou mais de `raio` km do ponto, entre `de` e `ate` (None = não se afastou). Vale o 2º
    ponto fora do raio: um ponto falso sozinho (o GPS que pula — ver posição falsa no HANDOFF-INSIGNIA) não derruba."""
    dist = "111.32 * sqrt(power({la}::float8 - %s, 2) + power(({lo}::float8 - %s) * cos(radians(%s)), 2))"
    achados = []
    cur.execute(f"""SELECT data_posicao FROM embarques_posicoes_historico
                     WHERE placa = ANY(%s) AND data_posicao > %s AND data_posicao <= %s
                       AND {dist.format(la='latitude', lo='longitude')} > %s
                     ORDER BY data_posicao LIMIT 1 OFFSET 1""", (pl.grafias(placa), de, ate, lat, lng, lat, raio))
    r = cur.fetchone()
    if r:
        achados.append(r[0])
    if fontes_gps._ativo(cur):
        cur.execute(f"""SELECT em FROM insignia_posicoes
                         WHERE placa_chave = %s AND em > %s AND em <= %s AND {dist.format(la='lat', lo='lng')} > %s
                         ORDER BY em LIMIT 1 OFFSET 1""", (pl.mercosul(placa), de, ate, lat, lng, lat, raio))
        r = cur.fetchone()
        if r:
            achados.append(r[0])
    return min(achados) if achados else None


def _placas_com_status(cur, t):
    """Placas cujo último registro até `t` é um status (pode já ter saído sozinho: quem decide é `_status_vigentes`)."""
    cur.execute("SELECT to_regclass('torre_status') IS NOT NULL")
    if not cur.fetchone()[0]:
        return []
    cur.execute("""SELECT placa FROM (SELECT DISTINCT ON (chave) placa, status FROM torre_status WHERE em <= %s
                                       ORDER BY chave, em DESC, id DESC) s WHERE status <> ''""", (t,))
    return [r[0] for r in cur.fetchall()]


def _so_cavalos(cur, placas_):
    """Das `placas_`, as chaves que são de cavalo ou truck: já puxaram carga e nunca foram a carreta de nenhuma."""
    chaves = sorted({pl.mercosul(p) for p in placas_ if p})
    if not chaves:
        return set()
    cur.execute(f"""SELECT {_CHAVE_CAVALO} FROM embarques_cargas c WHERE {_CHAVE_CAVALO} = ANY(%s)
                    EXCEPT SELECT {_CHAVE_CARRETA} FROM embarques_cargas c WHERE {_CHAVE_CARRETA} = ANY(%s)""", (chaves, chaves))
    return {r[0] for r in cur.fetchall()}


def _status_vigentes(cur, t, ultima):
    """{chave: status} que valem em `t`: o último marcado até `t`, não vazio, sem carga criada depois e sem a carreta
    ter se afastado. `ultima` = a última carga de cada carreta (a de `_livres_detalhe`)."""
    cur.execute("SELECT to_regclass('torre_status') IS NOT NULL")
    if not cur.fetchone()[0]:
        return {}
    cur.execute("""SELECT DISTINCT ON (chave) chave, placa, status, obs, por, em, lat, lng FROM torre_status
                    WHERE em <= %s ORDER BY chave, em DESC, id DESC""", (t,))
    out = {}
    for k, placa, status, obs, por, em, lat, lng in cur.fetchall():
        u = ultima.get(k)
        if not status or (u and u['criado'] > em):
            continue
        if lat is not None and _saiu_em(cur, placa, float(lat), float(lng), em, t):
            continue
        out[k] = {'status': status, 'obs': obs, 'por': por, 'em': em.isoformat()}
    return out


def historico_status(cur, placa, t=None, limite=100):
    """Os status da carreta, do mais novo ao mais velho, cada um com o que o encerrou: 'carga' (carga nova),
    'moveu' (se afastou), 'tirado' / 'trocado' (alguém mexeu) — o que veio primeiro; sem fim = vale agora."""
    t = t or datetime.utcnow()
    chave = pl.mercosul(placa)
    cur.execute("SELECT to_regclass('torre_status') IS NOT NULL")
    if not chave or not cur.fetchone()[0]:
        return []
    cur.execute("""SELECT placa, status, obs, por, em, lat, lng FROM torre_status WHERE chave = %s AND em <= %s
                    ORDER BY em DESC, id DESC LIMIT %s""", (chave, t, limite))
    regs = [dict(zip(('placa', 'status', 'obs', 'por', 'em', 'lat', 'lng'), r)) for r in cur.fetchall()][::-1]
    if not regs:
        return []
    cur.execute(f"""SELECT c.id, c.numero, c.criado_em FROM embarques_cargas c
                     WHERE %s IN ({_CHAVE_CARRETA}, {_CHAVE_CAVALO}) AND c.status <> 'Cancelada' AND NOT COALESCE(c.viagem_vazia, FALSE)
                       AND c.criado_em >= %s AND c.criado_em <= %s ORDER BY c.criado_em""", (chave, regs[0]['em'], t))
    cargas = cur.fetchall()
    out = []
    for i, s in enumerate(regs):
        if not s['status']:
            continue                                           # o "tirar" aparece como fim do anterior
        prox = regs[i + 1] if i + 1 < len(regs) else None
        ate = prox['em'] if prox else t
        fins = []
        carga = next((c for c in cargas if s['em'] < c[2] <= ate), None)
        if carga:
            fins.append({'tipo': 'carga', 'em': carga[2], 'carga': carga[1], 'carga_id': carga[0]})
        if s['lat'] is not None:
            saiu = _saiu_em(cur, s['placa'], float(s['lat']), float(s['lng']), s['em'], ate)
            if saiu:
                fins.append({'tipo': 'moveu', 'em': saiu})
        if prox:
            fins.append({'tipo': 'tirado' if not prox['status'] else 'trocado', 'em': prox['em'], 'por': prox['por']})
        fim = min(fins, key=lambda f: f['em']) if fins else None
        if fim:
            fim = {**fim, 'em': fim['em'].isoformat()}
        out.append({'status': s['status'], 'obs': s['obs'], 'por': s['por'], 'em': s['em'].isoformat(), 'fim': fim})
    return out[::-1]


# ── 2º nível da Frota completa (14/12/26): clicar na carreta abre as últimas cargas, com o administrativo de cada uma
# (manifesto, CTRB e coleta do robô; CTRC pela ordem de coleta), as anotações e os status.
DETALHE_CARGAS = 5             # 14/12/26, Gabriel: "umas 5 cargas tá bom"


def detalhe_carreta(cur, placa, t=None):
    t = t or datetime.utcnow()
    chave = pl.mercosul(placa)
    if not chave:
        raise ValueError('placa inválida')
    cur.execute(f"""
        SELECT c.id, c.numero, c.status, c.tipo_operacao, c.cliente_nome, c.origem_cidade, c.origem_uf,
               (SELECT d.cidade || COALESCE('/' || d.uf, '') FROM embarques_cargas_destinos d
                 WHERE d.carga_id = c.id ORDER BY d.ordem DESC LIMIT 1),
               c.criado_em, c.data_saida_real, c.data_conclusao, c.motorista_nome, c.cavalo_placa, c.carreta1_placa,
               c.manifesto_origem, c.ctrb_origem, c.coleta_origem, c.distancia_planejada_km
          FROM embarques_cargas c
         WHERE %s IN ({_CHAVE_CARRETA}, {_CHAVE_CAVALO}) AND c.status <> 'Cancelada' AND NOT COALESCE(c.viagem_vazia, FALSE)
           AND c.criado_em <= %s
         ORDER BY c.criado_em DESC LIMIT %s""", (chave, t, DETALHE_CARGAS))
    cols = ('id', 'numero', 'status', 'tipo', 'cliente', 'origem', 'origem_uf', 'destino', 'criado', 'saida', 'entrega',
            'motorista', 'cavalo', 'carreta', 'manifesto', 'ctrb', 'coleta', 'km')
    cargas = [dict(zip(cols, r)) for r in cur.fetchall()]
    ctrc = {}
    coletas = [c['coleta'] for c in cargas if c['coleta']]
    if coletas:
        cur.execute("SELECT to_regclass('embarques_programacao') IS NOT NULL")
        if cur.fetchone()[0]:
            cur.execute("""SELECT coleta_origem, ctrc_gerado FROM embarques_programacao
                            WHERE coleta_origem = ANY(%s) AND ctrc_gerado IS NOT NULL AND ctrc_gerado <> ''""", (coletas,))
            ctrc = dict(cur.fetchall())
    out = []
    for i, c in enumerate(cargas):
        ant = cargas[i + 1] if i + 1 < len(cargas) else None    # a carga ANTERIOR (a lista vem da mais nova)
        inicio = c['saida'] or c['criado']
        parada = _h(inicio, ant['entrega']) / 24 if ant and ant['entrega'] and inicio and inicio > ant['entrega'] else None
        out.append({'carga_id': c['id'], 'carga': c['numero'], 'status': c['status'], 'tipo': c['tipo'], 'cliente': c['cliente'],
                    'origem': f"{c['origem']}/{c['origem_uf']}" if c['origem'] and c['origem_uf'] else c['origem'],
                    'destino': c['destino'], 'criado': c['criado'].isoformat() if c['criado'] else None,
                    'saida': c['saida'].isoformat() if c['saida'] else None,
                    'entrega': c['entrega'].isoformat() if c['entrega'] else None,
                    'motorista': c['motorista'], 'cavalo': c['cavalo'], 'carreta': c['carreta'], 'manifesto': c['manifesto'], 'ctrb': c['ctrb'],
                    'coleta': c['coleta'], 'ctrc': ctrc.get(c['coleta']),
                    'km': float(c['km']) if c['km'] is not None else None,
                    'parada_antes_d': round(parada, 1) if parada is not None else None})
    cur.execute(f"""SELECT COUNT(*) FILTER (WHERE c.criado_em > %s), COUNT(*),
                           SUM(c.distancia_planejada_km) FILTER (WHERE c.criado_em > %s)
                      FROM embarques_cargas c
                     WHERE %s IN ({_CHAVE_CARRETA}, {_CHAVE_CAVALO}) AND c.status <> 'Cancelada' AND NOT COALESCE(c.viagem_vazia, FALSE)
                       AND c.criado_em > %s AND c.criado_em <= %s""",
                (t - timedelta(days=30), t - timedelta(days=30), chave, t - timedelta(days=90), t))
    n30, n90, km30 = cur.fetchone()
    paradas = [x['parada_antes_d'] for x in out if x['parada_antes_d'] is not None]
    return {'placa': placa, 'chave': chave, 'cargas': out,
            'resumo': {'cargas_30d': n30, 'cargas_90d': n90, 'km_plan_30d': round(float(km30)) if km30 else 0,
                       'parada_media_d': round(sum(paradas) / len(paradas), 1) if paradas else None},
            'anotacoes': historico_anotacoes(cur, placa), 'status': historico_status(cur, placa, t)}


# ── a consulta única ───────────────────────────────────────────────────────────────────────
def _instante(dia, agora):
    """(t, retrato): ao vivo = agora; dia anterior = o último segundo daquele dia (Brasília), em UTC."""
    agora = agora or datetime.utcnow()
    retrato = dia is not None and dia < (agora - BRT).date()
    t = (datetime.combine(dia + timedelta(days=1), datetime.min.time()) + BRT - timedelta(seconds=1)
         if retrato else agora)
    return t, retrato


def montar(cur, dia=None, agora=None):
    """`dia` (date, de Brasília): None ou hoje = AO VIVO; anterior = RETRATO daquele dia,
    no instante da meia-noite. `agora` (UTC) só para teste — simula o "ao vivo" no passado."""
    t, retrato = _instante(dia, agora)
    cargas = _cargas(cur, t, retrato)
    _marcar_nao_fechadas(cur, t, cargas)
    ordens = _ordens_do_dia(cur, t)
    fr = frota(cur, t, cargas, ordens)
    out = {
        'modo': 'retrato' if retrato else 'ao_vivo',
        'dia': ((t - BRT).date()).isoformat(),
        'instante': t.isoformat(),
        'caixas': caixas(t, cargas, ordens, retrato),
        'frota': fr,
        'excecoes': excecoes(cur, t, cargas, ordens, fr),
        'linha_do_tempo': linha_do_tempo(cur, t, [f['chave'] for f in fr['carretas'] if f['grupo'] != 'terceiro'],
                                         rotulos=fr.pop('_rotulos')),
        'produtividade': {**produtividade(cur, t, ordens, fr), 'pontualidade': pontualidade(t, cargas)},
    }
    if not retrato:
        out['relogios'] = relogios(cur, t)
        out['proximas'] = proximas(cur, t, fr)
    return out
