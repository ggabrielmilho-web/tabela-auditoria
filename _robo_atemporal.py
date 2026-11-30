# -*- coding: utf-8 -*-
"""ROBO ATEMPORAL — reconstroi o ciclo de vida da viagem lendo o HISTORICO.

Por que existe: o worker de hoje e um AMOSTRADOR AO VIVO. A cada 60 s ele pergunta "onde o
caminhao esta agora?" e so age se a posicao estiver fresca (FRESCOR_H=12 h), parada e dentro
do raio. O maior buraco mediano do rastreador de carreta e 12,0 h — os dois numeros colidem,
e por isso 144 chegadas que ESTAO no banco nunca foram marcadas. Medido em 08/09/2026.

E pior: uma transicao perdida mata as seguintes. O worker so procura chegada com status
'Em rota', e o status so avanca se a saida foi vista. Com saida gravada, a chegada aparece
em 73% dos casos; sem saida gravada, em 2%. Um estado por vez nao se recupera.

Este robo faz o contrario: le a serie inteira de posicoes de uma vez e deriva o ciclo
completo (saida -> chegada -> entrega) num passe so. Nao depende de estar olhando na hora
certa, entao pode rodar quantas vezes quiser — cada rodada reabre as perguntas e ve se o
mundo respondeu. E o lado convergente: o passado fica mais correto com o tempo em vez de
congelado errado.

REGRAS (secao 4.3 do handoff):
  * saiu da origem        GPS > 30 km depois de ter estado la  -> Em rota
  * chegou ao destino     GPS <= 20 km  (ou <= 60 km com parada >= 2 h, p/ metropole)
  * entregue              saiu do destino, OU ficou 24 h nele
  * manifesto novo da mesma carreta encerra a anterior — SO com prova de chegada (secao 18.2)
  * SILENCIO NUNCA E EVENTO: sem evidencia, nao mexe. Fica pendente e volta amanha.

O QUE ELE NAO FAZ:
  * nao reabre carga fechada. Se o fato esta certo e o instante errado, corrige o instante.
  * nao inventa entrega onde nao houve chegada — marca 'sem_prova_revisar' para o humano.
  * nao encosta em carga lancada a mao (use --tudo para incluir).

    python -X utf8 _robo_atemporal.py                    # dry-run
    python -X utf8 _robo_atemporal.py --aplicar
    python -X utf8 _robo_atemporal.py --aplicar --tudo   # inclui carga lancada a mao
"""
import os, sys, csv, argparse
from collections import Counter, defaultdict
from datetime import datetime, timedelta, time as _time, timezone
# A pasta do proprio arquivo, nao um caminho cravado: estes scripts precisam rodar
# TAMBEM dentro do container (Linux), que e de onde o robo atemporal corrige os dados
# de producao. O `c:/Phyton-Projetos/...` que estava aqui quebrava com FileNotFoundError.
_AQUI = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _AQUI)
os.chdir(_AQUI)
sys.stdout.reconfigure(encoding='utf-8', errors='replace')
import psycopg2
from dotenv import load_dotenv
load_dotenv('.env')
import geocoding, placas as pl
import fontes_gps
import embarques_regua as regua
from embarques_regua import (perto_com_parada, RAIO_CHEGADA, RAIO_METRO,
                             RAIO_ORIGEM, RAIO_SAIDA_DESTINO, PARADA_MIN_H, PARADO_KMH,
                             parado, JANELA_EVIDENCIA_D)

# Raios, limiares e a decisao de chegada vivem em embarques_regua.py — fonte unica.
DWELL_H = 24.0
JANELA_FUTURO_D = JANELA_EVIDENCIA_D   # da regua: mesmo horizonte da reanalise
SENSOR_CAVALO = os.getenv('EMBARQUES_SENSOR_CAVALO', 'false').lower() in ('1', 'true', 'sim')
SENSOR_CAVALO_FATOR = float(os.getenv('EMBARQUES_SENSOR_CAVALO_FATOR', '3'))
SAIDA_CARREGAMENTO = os.getenv('EMBARQUES_SAIDA_CARREGAMENTO', 'false').lower() in ('1', 'true', 'sim')
SAIDA_JANELA_H = float(os.getenv('EMBARQUES_SAIDA_JANELA_H', '48'))
SAIDA_PARADA_MIN = float(os.getenv('EMBARQUES_SAIDA_PARADA_MIN', '60'))
SAIDA_GRAVADA_BLOCO = os.getenv('EMBARQUES_SAIDA_GRAVADA_BLOCO', 'false').lower() in ('1', 'true', 'sim')
SAIDA_BLOCO_FECHADO = os.getenv('EMBARQUES_SAIDA_BLOCO_FECHADO', 'false').lower() in ('1', 'true', 'sim')
GUARDA_SALTO = os.getenv('EMBARQUES_GUARDA_SALTO', 'false').lower() in ('1', 'true', 'sim')
GUARDA_PONTO = os.getenv('EMBARQUES_GUARDA_PONTO', 'false').lower() in ('1', 'true', 'sim')
FATOR_ESTRADA = float(os.getenv('EMBARQUES_FATOR_ESTRADA', '1.25'))   # rota / linha reta: mediana 1,27 (1.343 cargas, 20/10)
VEL_MAX_CRIVEL = 100.0    # km/h medios: acima disso o par saida/chegada nao e a mesma viagem
AUTOR = 'Robo atemporal'
ROTULO_ESTAVEL = os.getenv('EMBARQUES_ROTULO_ESTAVEL', 'false').lower() in ('1', 'true', 'sim')
PARADAS_GR = fontes_gps.paradas_gr_ligado()
# ÂNCORA (EMBARQUES_ANCORA, 15/10/26 — PROPOSTA-ANCORA.md): o ponto do CLIENTE de destino e três campos NOVOS ao lado
# dos de hoje ("No cliente desde", "Saiu do cliente", "Na região do cliente"). Nunca toca saída, chegada, conclusão
# ou status. Desligada, nada aqui roda e a leitura é a de sempre (E0).
import embarques_ancora as _anc


def _editada_a_mao(cur, carga_id):
    """Alguém de verdade mexeu na carga (log com usuário: edição na tela, "confirmar entrega"). Não é a lista de
    autores da reconciliação: as correções por script ("Correção placa SSW", 506 cargas) não são pessoa."""
    cur.execute("SELECT 1 FROM embarques_cargas_log WHERE carga_id = %s AND usuario_id IS NOT NULL LIMIT 1", (carga_id,))
    return cur.fetchone() is not None
ANCORA = _anc.ligado()
# ÂNCORA ESTÁVEL (19/10/26) — atrás de EMBARQUES_ANCORA_ESTAVEL. O ponto aprendido anda CENTÍMETROS a cada refresh
# (o `aprender` reaprende as cargas das últimas 72 h quando o GPS atrasado chega e a mediana das provas mexe na 6ª casa:
# C-2026-001119 -20.201502 -> 504 -> 502 -> 501 -> 500 -> 499 -> 500 -> 496 em 2 dias), e o motor regravava toda
# diferença: 198 linhas de ancora_lat em 3 dias, ~20 cargas por refresh. Com a chave, o mesmo tipo de âncora a até
# ANCORA_TOL_M do ponto gravado não é regravado (o raio do cliente é 2 km).
ANCORA_ESTAVEL = os.getenv('EMBARQUES_ANCORA_ESTAVEL', 'false').lower() in ('1', 'true', 'sim')
ANCORA_TOL_M = float(os.getenv('EMBARQUES_ANCORA_TOL_M', '50'))
import re as _re


def _sem_horas(rotulo):
    """'metropole(55km/32h)' -> 'metropole(55km)': o rotulo sem a permanencia, que cresce com a janela."""
    return _re.sub(r'/\d+h\)', ')', rotulo or '')

ap = argparse.ArgumentParser()
ap.add_argument('--desde', default='2026-08-01')
ap.add_argument('--ate', default='2026-09-08')
ap.add_argument('--aplicar', action='store_true')
ap.add_argument('--tudo', action='store_true', help='inclui carga lancada a mao')
ap.add_argument('--csv', default='_robo_atemporal.csv')
A = ap.parse_args()
HOJE = datetime.now(timezone.utc).replace(tzinfo=None)   # as posicoes sao UTC (§10); now() local abria um buraco de 3 h no lab (Windows/BRT)

cn = psycopg2.connect(host=os.getenv('DB_HOST'), port=os.getenv('DB_PORT'), dbname=os.getenv('DB_NAME'),
                      user=os.getenv('DB_USER'), password=os.getenv('DB_PASSWORD'))
cur = cn.cursor()

filtro = '' if A.tudo else 'AND COALESCE(c.criada_por_robo,FALSE)'
# §24 — carga com ligacao (`continua_em`), `Continuada` e `Desengatada` no PATIO pertencem ao
# robo diario (documento). Aqui o motor derivaria `Entregue` pelo manifesto novo da carreta e
# REESCREVERIA o status — 27 cargas oscilando por rodada no ensaio. Vazio com a chave desligada.
import embarques_continuacao as _ec
filtro += _ec.filtro_ativas(cur)
# `saida_fonte` (EMBARQUES_PARADAS_GR, 13/10/26): de onde veio a saída gravada — 'parada_gr' quando é o fim da
# parada da GR. Só é lida e gravada com a chave: desligada, a base e a leitura são as de sempre (E0). Estes
# scripts não passam pelo `garantir_colunas` do robô diário (§22.8 nº 1), então a coluna nasce aqui com --aplicar.
_SQL_SAIDA_FONTE = 'NULL::varchar'
if PARADAS_GR:
    cur.execute("SELECT 1 FROM information_schema.columns WHERE table_name = 'embarques_cargas' "
                "AND column_name = 'saida_fonte'")
    _tem_sf = cur.fetchone() is not None
    if not _tem_sf and A.aplicar:
        cur.execute("ALTER TABLE embarques_cargas ADD COLUMN IF NOT EXISTS saida_fonte VARCHAR(32)")
        cn.commit()
        _tem_sf = True
    if _tem_sf:
        _SQL_SAIDA_FONTE = 'c.saida_fonte'
cur.execute(f"""SELECT c.id,c.numero,c.status,c.encerrada_motivo,COALESCE(c.entregue_auto,FALSE),
                       COALESCE(c.saida_auto,FALSE),c.data_carregamento,c.data_saida_real,
                       c.inicio_viagem,c.no_local_desde,c.data_conclusao,c.no_local_fonte,
                       c.origem_latitude,c.origem_longitude,c.cavalo_placa,c.carreta1_placa,
                       c.carreta2_placa,COALESCE(c.viagem_vazia,FALSE),
                       COALESCE(c.criada_por_robo,FALSE),c.distancia_planejada_km,
                       d.latitude,d.longitude,d.cidade,
                       c.origem_cidade,c.origem_uf,d.uf,{_SQL_SAIDA_FONTE}
                  FROM embarques_cargas c
                  LEFT JOIN embarques_cargas_destinos d ON d.carga_id=c.id
                       AND d.ordem=(SELECT MIN(ordem) FROM embarques_cargas_destinos x WHERE x.carga_id=c.id)
                 WHERE c.data_carregamento BETWEEN %s AND %s
                   AND c.status <> 'Cancelada' {filtro}
                 ORDER BY c.data_carregamento, c.id""", (A.desde, A.ate))
CARGAS = cur.fetchall()

# "manifesto novo da mesma carreta": 1 carga = 1 manifesto, entao a proxima carga da placa serve.
#
# Os indices sao NOMEADOS de proposito. Eram posicionais (r[16], r[14]) e em 09/09/26
# acrescentar uma coluna ao SELECT os deslocou em silencio: o `vazia` virou `carreta2` e a
# `carreta1` virou `cavalo`, e o robo passou a parear manifesto pela placa errada sem
# reclamar de nada. Indice posicional sobre SELECT que cresce e armadilha esperando o dia.
_COL = {c: i for i, c in enumerate(
    ('id', 'numero', 'status', 'encerrada_motivo', 'entregue_auto', 'saida_auto',
     'data_carregamento', 'data_saida_real', 'inicio_viagem', 'no_local_desde',
     'data_conclusao', 'no_local_fonte', 'origem_latitude', 'origem_longitude',
     'cavalo_placa', 'carreta1_placa', 'carreta2_placa', 'viagem_vazia',
     'criada_por_robo', 'distancia_planejada_km', 'dest_lat', 'dest_lng', 'dest_cidade',
     'origem_cidade', 'origem_uf', 'dest_uf', 'saida_fonte'))}
assert len(_COL) == len(CARGAS[0]), (
    'o SELECT e o mapa de colunas divergiram: %d x %d' % (len(_COL), len(CARGAS[0])))

# ÂNCORA: com --aplicar o motor prepara (colunas, geocodificação nova, pátios 1x/dia, aprendizado incremental) e
# lê, numa consulta à parte, o CNPJ/tomador de cada carga e os campos novos gravados. Em simulação (sem --aplicar)
# usa o aprendizado que já estiver no banco.
_ANC = {}
if ANCORA:
    if A.aplicar:
        _res_anc = _anc.preparar(cur, A.desde)
        cn.commit()
        print(f'ancora: {_res_anc}')
    _tem_anc = _anc.colunas_existem(cur)
    _cols_anc = ', '.join(f'c.{k}' if _tem_anc else f'NULL AS {k}' for k in _anc.CAMPOS)
    cur.execute(f"""SELECT c.id, c.destino_cnpj, c.cliente_nome, {_cols_anc} FROM embarques_cargas c
                     WHERE c.data_carregamento BETWEEN %s AND %s""", (A.desde, A.ate))
    for _r in cur.fetchall():
        _ANC[_r[0]] = dict(zip(('dcnpj', 'tomador') + _anc.CAMPOS, _r[1:]))

# TERCEIRO MUDO NO DESTINO (30/11/26): nasce desligada (0). Ver a regra no laco.
TERCEIRO_MUDO_H = float(os.getenv('EMBARQUES_TERCEIRO_MUDO_H', '0') or 0)
_TERCEIRO = set()
if TERCEIRO_MUDO_H > 0:
    cur.execute("SELECT id FROM embarques_cargas WHERE tipo_operacao = 'Terceiro' AND data_carregamento BETWEEN %s AND %s",
                (A.desde, A.ate))
    _TERCEIRO = {r[0] for r in cur.fetchall()}

prox = defaultdict(list)
for r in CARGAS:
    if not r[_COL['viagem_vazia']] and r[_COL['carreta1_placa']]:
        prox[pl.mercosul(r[_COL['carreta1_placa']])].append(
            (r[_COL['data_carregamento']], r[_COL['numero']], r[_COL['id']]))
for k in prox:
    prox[k].sort()

# A evidência da carga termina na próxima carga do MESMO VEÍCULO (EMBARQUES_JANELA_VEICULO, 13/10/26
# — o porquê está em embarques_regua, onde a régua mora; o aferidor usa a mesma).
_por_veic = {}
if regua.JANELA_VEICULO:
    cur.execute(regua.SQL_CARGAS_POR_VEICULO, (A.desde,))
    _por_veic = regua.indice_por_veiculo(cur.fetchall(), pl.mercosul)


def _teto_veiculo(placa, dcarg, cid):
    return regua.teto_veiculo(_por_veic, pl.mercosul(placa or ''), dcarg, cid)


def serie(placa, ini, fim):
    if not placa:
        return []
    cur.execute(f"""SELECT data_posicao,latitude,longitude,velocidade,odometer
                     FROM {fontes_gps.historico(cur)} h
                    WHERE placa=ANY(%s) AND data_posicao>=%s AND data_posicao<%s
                    ORDER BY data_posicao""",
                (pl.grafias(str(placa).strip().upper()), ini, fim))
    # posicao falsa nao e evidencia (§23.3) — mesma regua do mapa e do KPI
    _brutos = [(d, float(la), float(ln), v, o) for d, la, ln, v, o in cur.fetchall() if la is not None and ln is not None]
    _limpos = regua.sem_posicao_falsa(_brutos)
    cur_rows = _limpos
    return cur_rows


def _saida_de(d_org):
    """A SAIDA derivada de uma serie ja projetada na origem.

    Extraida para que carreta e cavalo sejam julgados pela MESMA regua — duas copias desta
    conta em dois lugares e exatamente como os leitores divergem (§20.6).

    A saida e o ULTIMO ponto visto DENTRO do raio da origem, nao o primeiro visto fora. Com a
    carreta transmitindo a cada 12 h o "primeiro ponto fora" pode estar a centenas de km, e ai
    o par saida/chegada descrevia 94 km em 20 min (282 km/h) na C-2026-000642.
    """
    if not d_org:
        return None, None
    t_org, _ = perto_com_parada(d_org, RAIO_ORIGEM, RAIO_METRO)
    if not t_org:
        return None, None
    saiu = next((d for d, k, v in d_org if k > RAIO_ORIGEM and d > t_org), None)
    if not saiu:
        return None, t_org
    dentro = [d for d, k, v in d_org if k <= RAIO_ORIGEM and t_org <= d < saiu]
    return (max(dentro) if dentro else saiu), t_org



def _pontas(pts_, ola, oln, dla, dln):
    """(d_org, d_dst, mexeu) — triplas (instante, km, vel) de uma serie contra as duas pontas
    da perna, com o LADO DA PERNA aplicado (embarques_regua.lado): ponto mais perto da outra
    ponta fica LONGE. Chave desligada: as distancias cruas, identico ao que era.

    `mexeu` = o lado reclassificou algum ponto DENTRO DA AREA DA ORIGEM (raio de metropole).
    So acontece em perna curta: em perna longa o ponto mais perto do destino esta a centenas
    de km da origem, fora de qualquer raio. A 1a versao desta flag olhava a serie inteira e
    disparava em TODA viagem concluida (o fim da viagem sempre esta "mais perto do destino"):
    no lab reescreveu a saida de 24 cargas longas, Serra -> Uberlandia inclusive."""
    _o = [geocoding.km_entre(la, ln, float(ola), float(oln)) if ola is not None else None
          for _d, la, ln, _v in pts_]
    _t = [geocoding.km_entre(la, ln, float(dla), float(dln)) if dla is not None else None
          for _d, la, ln, _v in pts_]
    d_o = [(p[0], regua.lado(o, t), p[3]) for p, o, t in zip(pts_, _o, _t) if o is not None]
    d_t = [(p[0], regua.lado(t, o), p[3]) for p, o, t in zip(pts_, _o, _t) if t is not None]
    mexeu = regua.RAIO_PERNA and any(o is not None and t is not None and o <= RAIO_METRO and t <= o
                                     for o, t in zip(_o, _t))
    return d_o, d_t, mexeu


mudancas, resumo, detalhe = [], Counter(), []

for (cid, num, status, motivo, auto, saida_auto, dcarg, dsaida, inicio, nolocal, dconc,
     nolocal_fonte, ola, oln, cav, c1, c2, vazia, robo, dist_plan, dla, dln, dcid,
     ocid, ouf, duf, saida_fonte) in CARGAS:

    ini = datetime.combine(dcarg, _time()) - timedelta(hours=12)
    fim = min(HOJE, datetime.combine(dcarg, _time()) + timedelta(days=JANELA_FUTURO_D))

    def _fim_de(placa):
        """Fim da janela para a série DESTA placa: o veículo que começou outra carga não testemunha
        mais esta (EMBARQUES_JANELA_VEICULO). Desligada, é o `fim` de sempre."""
        _t = _teto_veiculo(placa, dcarg, cid)
        return min(fim, _t) if _t else fim

    # SENSOR: a carreta e a identidade da carga; se ela nao fala, o cavalo mede. Com
    # EMBARQUES_JANELA_VEICULO, "fala" e ter ponto na janela DESTA carga: carreta que so transmite
    # depois de comecar a carga seguinte esta muda nesta, e o cavalo mede (o aferidor escolhe igual).
    # A CONTAGEM do emprestimo do cavalo (abaixo) continua sobre a janela inteira, como sempre — cortar
    # a contagem mudava o emprestimo por acaso: no lab de 13/10 a C-2026-001276 perdia a chegada do
    # cavalo (05/10 21:13) para a carreta congelada.
    pts, sensor, _n_pts_orig = [], None, 0
    for placa, papel in ((c1, 'carreta1'), (c2, 'carreta2'), (cav, 'cavalo')):
        if placa:
            s = serie(placa, ini, _fim_de(placa))
            if s:
                pts, sensor = s, f'{papel}:{placa}'
                # o emprestimo do cavalo compara contra a serie ORIGINAL da carreta (janela inteira)
                _n_pts_orig = len(serie(placa, ini, fim)) if regua.JANELA_VEICULO else len(s)
                break
    _teto_sensor = _teto_veiculo(sensor.split(':', 1)[1], dcarg, cid) if sensor else None
    if not pts:
        resumo['cega — sem posicao, nada a decidir'] += 1
        continue

    # ── CARRETA CONGELADA NA 3S (LAB 07/10/26) — atras de EMBARQUES_CARRETA_CONGELADA.
    # Repeticao de posicao com odometro parado ENQUANTO a SM da Insignia diz que o cavalo
    # engatado estava longe: o trecho repetido nao e evidencia, e o cavalo tapa. Ver
    # fontes_gps.descongelar (C-1363, C-1276).
    # O CAVALO TAPA A CARRETA (EMBARQUES_CAVALO_TAPA, 15/10/26): o mesmo, com a prova também pelas duas séries
    # (sem SM) e os SILÊNCIOS da carreta tapados — C-2026-001563. A troca da SM continua sendo o piso.
    if sensor and sensor.startswith('carreta') and cav and fontes_gps.cavalo_tapa_ligado():
        _pts2, _tapa = fontes_gps.tapar_com_cavalo(cur, sensor.split(':', 1)[1], cav, pts,
                                                   serie(cav, ini, _fim_de(cav)), dcarg,
                                                   dest=(float(dla), float(dln)) if dla is not None else None)
        if _tapa:
            pts = _pts2
            resumo[f"cavalo tapou a carreta (prova: {_tapa['prova']})"] += 1
    elif sensor and sensor.startswith('carreta') and cav and fontes_gps.congelada_ligado():
        _pts2, _ntir, _npos = fontes_gps.descongelar(cur, sensor.split(':', 1)[1], cav, pts,
                                                     serie(cav, ini, _fim_de(cav)), dcarg)
        if _ntir:
            pts = _pts2
            resumo['carreta congelada: trechos trocados pelo cavalo da SM'] += 1

    # As listas carregam a VELOCIDADE junto desde 09/09/26: sem ela o raio estrito nao
    # consegue separar "chegou e parou" de "cruzou a borda do anel a 80 km/h".
    # O LADO DA PERNA (EMBARQUES_RAIO_PERNA) vive em `_pontas`: em perna curta, ponto mais
    # perto da outra ponta nao conta para esta. Desligado, e a conta de sempre.
    # `_lado_mexeu`: o lado reclassificou ponto da area da ORIGEM — so entao a saida gravada
    # pela regua antiga pode estar errada (ver `_saida_perna`).
    d_org, d_dst, _lado_mexeu = _pontas(pts, ola, oln, dla, dln)

    # ── SAIDA: precisa ter estado na origem e depois se afastado
    # A saida e o ULTIMO ponto visto DENTRO do raio da origem, nao o primeiro visto fora.
    # Com a carreta transmitindo a cada 12 h, o "primeiro ponto fora" pode estar a centenas
    # de km — e ai o par saida/chegada descrevia 94 km em 20 min (282 km/h) na C-2026-000642.
    # O ultimo ponto no patio e o instante da partida a menos do intervalo de amostragem.
    n_saida, t_org = _saida_de(d_org)

    # ── SENSOR EMPRESTADO DO CAVALO (23/09/2026) — atras de EMBARQUES_SENSOR_CAVALO.
    #
    # O motor ja caia no cavalo, mas so quando a carreta tinha ZERO ponto (`if s: break`):
    # uma carreta com 1 ponto vencia um cavalo com 900. O aferidor ja media essa populacao e
    # lhe deu nome — `S3`, "cavalo mede melhor que a carreta em uso", 120 cargas em 30 dias.
    #
    # O emprestimo e ADITIVO, a mesma filosofia do `chegada_emprestada`: nunca APAGA o que a
    # carreta deu, e so corrige quando o instante do cavalo e ANTERIOR. O frame congelado
    # sempre ATRASA o evento (a placa acorda tarde e longe) — nunca o adianta. Medido em 120
    # cargas: 24 saidas e 27 chegadas que nao existiam passam a existir, 19 saidas e 12
    # chegadas sao antecipadas, e PERDA e impossivel por construcao. As saidas corrigidas
    # saem de mediana 2,6 dias do carregamento para 0,7 (18 de 19 melhoram).
    #
    # A GUARDA que justifica o modelo carreta-cêntrico continua valendo: o cavalo pode estar
    # puxando OUTRA carreta. Por isso so empresta quando ele esteve na ORIGEM desta carga —
    # sem essa guarda, 5 saidas e 1 chegada eram PERDIDAS para viagem alheia.
    _pcav, _cav_vale = None, False
    if SENSOR_CAVALO and sensor and sensor.startswith('carreta') and cav and ola is not None:
        _pcav = serie(cav, ini, _fim_de(cav))
        _n_cav = len(serie(cav, ini, fim)) if regua.JANELA_VEICULO else len(_pcav)
        if _pcav and _n_cav > SENSOR_CAVALO_FATOR * max(1, _n_pts_orig):
            _dorg_cav, _, _ = _pontas(_pcav, ola, oln, dla, dln)
            _cav_vale = bool(_dorg_cav) and min(k for _, k, _v in _dorg_cav) <= RAIO_ORIGEM
            if _cav_vale:
                _s_cav, _t_cav = _saida_de(_dorg_cav)
                if _s_cav is not None and (n_saida is None
                                           or _s_cav < n_saida - timedelta(minutes=30)):
                    resumo['saida do cavalo: ' + ('preencheu' if n_saida is None
                                                  else 'antecipou')] += 1
                    n_saida, t_org = _s_cav, (t_org or _t_cav)

    _saida_corrigida = False
    # ── SAIDA EM PASSAGEM: corrigir para o BLOCO DE CARREGAMENTO (23/09/2026)
    # Atras de EMBARQUES_SAIDA_CARREGAMENTO.
    #
    # A origem so pergunta "esteve la?" (embarques_regua.py:130) e `saiu` e a PRIMEIRA saida
    # do raio — entao um caminhao que PASSA pela origem, segue adiante e volta no dia seguinte
    # para carregar tem a saida carimbada na passagem. C-2026-001064: passou por Resende a
    # 82 km/h rumo a Seropedica, voltou 18 h depois e carregou; a saida ficou 29 h adiantada.
    #
    # NAO se troca a regra: medido sobre 565 cargas, exigir parada na origem muda 14 e so 1
    # melhora, e ancorar sempre no ultimo bloco perde 29 saidas. O que funciona e CORRIGIR
    # onde ha prova: um bloco de parada sustentada no raio da origem que TERMINA depois da
    # saida ja calculada, dentro de uma janela curta. Fora disso nada muda.
    #
    # A regua da melhora e a VELOCIDADE MEDIA IMPLICITA (rota planejada / duracao ate a
    # chegada): as 22 corrigidas saiam de 4,8..24 km/h — nenhum caminhao faz uma viagem
    # inteira a 5 km/h — e vao para 25..90. 21 das 22 melhoram. A 22a (C-1064) passaria a
    # 117 km/h porque o bloco dela termina no frame congelado, e por isso a guarda de
    # VEL_MAX_CRIVEL abaixo a rejeita: evidencia congelada nao corrige nada.
    if SAIDA_CARREGAMENTO and n_saida is not None and ola is not None and pts:
        _cds = [(la_, ln_) for _d, la_, ln_, _v in pts]
        _vls = [v_ for _d, _la, _ln, v_ in pts]
        _ins = [d_ for d_, _la, _ln, _v in pts]
        _blc = geocoding._bloco_de_carregamento(_cds, float(ola), float(oln), RAIO_ORIGEM,
                                                _vls, _ins, None, PARADO_KMH, SAIDA_PARADA_MIN)
        # BLOCO ABERTO NÃO DÁ SAÍDA (20/10/26) — atrás de EMBARQUES_SAIDA_BLOCO_FECHADO. O bloco que contém o ÚLTIMO ponto
        # da série ainda não acabou: o veículo segue no raio da origem, e o "fim do bloco" é só o ponto mais novo. A correção
        # gravava esse ponto, o bloco crescia a cada refresh e a saída andava junto (C-2026-001695: 15:06 → 15:11 → … → 17:21,
        # parado em Itatiaia à espera do manifesto; C-1620 nasceu assim, sem saída). Aberto, não corrige; sem saída gravada,
        # não afirma nenhuma — a passagem que o `_saida_de` achou antes do bloco não é a partida de quem ainda está lá.
        if SAIDA_BLOCO_FECHADO and _blc is not None and _blc[1] == len(_ins) - 1:
            resumo['bloco de carregamento aberto: saida aguarda o fim do bloco'] += 1
            if not dsaida:
                n_saida = None
            _blc = None
        if _blc is not None:
            _fim_blc = _ins[_blc[1]]
            _dh = (_fim_blc - n_saida).total_seconds() / 3600.0
            # SAIDA GRAVADA DENTRO DO CARREGAMENTO (19/10/26) — atras de EMBARQUES_SAIDA_GRAVADA_BLOCO.
            # O worker carimba a saida pela regua do NOME (`_saiu_da_cidade`: nome mudou e > 5 km): ponto de carga
            # em municipio vizinho "sai" no 1o ciclo depois de a carga nascer, com o caminhao ainda carregando
            # (C-2026-001652: Doce Mineiro na BR-153, que a 3S chama de Centralina, 9,5 km de Canapolis — saida
            # 16/10 19:59, carregou ate 17/10 07:59). A correcao acima compara o bloco com a saida DO MOTOR, que ja
            # esta no fim do bloco, e a do worker ficava de pe. Aqui ela tambem olha a GRAVADA — automatica, fora
            # de perna vazia, dentro do bloco — e so quando a do motor nao passa do fim do bloco. Medido em 28 d:
            # 8 cargas com a placa parada num municipio vizinho de nome diferente (2 a 19 h adiantadas).
            # A PROVA de que ela foi carimbada carregando: depois dela o veiculo ainda fica PARADO >= SAIDA_PARADA_MIN no
            # bloco. Sem isto (1a versao, lab de 19/10) a regra pegava 31 cargas em vez das ~8: o bloco inclui o trecho
            # RODANDO dentro dos 30 km, e a saida do worker no meio desse trecho (o caminhao ja tinha saido da cidade) era
            # empurrada 30–90 min adiante, para a saida do raio — piorava a precisao em ~20 cargas.
            def _parado_depois(t0):
                maior, desde_ = 0.0, None
                for _i in range(_blc[0], _blc[1] + 1):
                    _t, _v = _ins[_i], _vls[_i]
                    if _t is None or _t < t0:
                        continue
                    if _v is None or float(_v) <= PARADO_KMH:
                        desde_ = desde_ or _t
                        maior = max(maior, (_t - desde_).total_seconds() / 60.0)
                    else:
                        desde_ = None
                return maior
            if (SAIDA_GRAVADA_BLOCO and dsaida and saida_auto and not vazia and _ins[_blc[0]] <= dsaida
                    and n_saida <= _fim_blc + timedelta(minutes=30)
                    and 0.5 <= (_fim_blc - dsaida).total_seconds() / 3600.0 <= SAIDA_JANELA_H
                    and _parado_depois(dsaida) >= SAIDA_PARADA_MIN):
                _dh = (_fim_blc - min(n_saida, dsaida)).total_seconds() / 3600.0
                if _dh >= 0.5:
                    resumo['saida gravada dentro do carregamento (worker pelo nome)'] += 1
            if 0.5 <= _dh <= SAIDA_JANELA_H:
                # A saida NUNCA pode ser posterior a chegada ja gravada: corrigir para
                # depois dela faz o motor limpar a chegada por coerencia, e o efeito
                # liquido da correcao vira PERDA. Medido: 7 cargas.
                _ok = not (nolocal and _fim_blc >= nolocal)
                if nolocal and dist_plan and nolocal > _fim_blc:
                    _hh = (nolocal - _fim_blc).total_seconds() / 3600.0
                    _ok = _hh > 0 and float(dist_plan) / _hh <= VEL_MAX_CRIVEL
                if _ok:
                    n_saida, _saida_corrigida = _fim_blc, True
                    resumo['saida corrigida: passagem -> bloco de carregamento'] += 1
                else:
                    resumo['saida NAO corrigida: bloco implicaria velocidade impossivel'] += 1

    # ── SAIDA PELA PARADA DA GR (EMBARQUES_PARADAS_GR, 13/10/26 — item 12 da lista de testes).
    # A coleta da Insignia passou a seguir o cavalo DEPOIS de ele sair (documento, OC ou SM emitidos depois
    # da saida: C-1484, C-1490, C-1506): a serie comeca longe da origem e o GPS nao tem saida para dar. A GR
    # guarda as paradas dos 30 dias anteriores, e o fim da ultima parada na cidade de origem antes do 1o
    # ponto e a saida (fontes_gps.saida_pela_parada — a mesma regua do aferidor). So preenche o que o GPS nao
    # deu, e a fonte vai para `saida_fonte`: e outra medida (o ponto de carga, nao o raio de 30 km).
    # `t_org is None`: o GPS NUNCA viu a placa na origem (a mesma pergunta do V1 do aferidor). Caminhao que
    # vem de longe e esta carregando agora tem o 1o ponto longe tambem — e ali a parada antiga na cidade
    # seria uma saida inventada.
    _saida_gr = None
    if (PARADAS_GR and n_saida is None and t_org is None and not vazia and sensor
            and sensor.startswith('cavalo') and cav
            and d_org and d_org[0][1] > RAIO_ORIGEM and fontes_gps.paradas_valem(cur, cav)):
        _saida_gr = fontes_gps.saida_pela_parada(cur, cav, ocid, ouf, dcarg, pts[0][0],
                                                 ate=_teto_veiculo(cav, dcarg, cid))
        if _saida_gr:
            n_saida = _saida_gr
            resumo['saida pela parada da GR (coleta comecou fora da origem)'] += 1


    # ── CHEGADA: SO DEPOIS DE TER SAIDO.
    # A 1a versao varria a serie inteira e por isso gravou 18 cargas com chegada ANTERIOR a
    # saida — o veiculo passa perto do destino antes de partir (na viagem vazia isso e quase
    # garantido: a perna vazia termina onde ele ja estava). O piso e a saida; sem saida, o
    # instante em que esteve na origem; sem nenhum dos dois, a serie inteira.
    # O piso tem de ser o MAIOR entre a saida que o GPS mostra e a que ja esta gravada.
    # Usar so a do GPS fazia o robo gravar uma chegada valida para ele e invalida para a
    # regra de coerencia (que olha o banco) — ele gravava, descartava e recalculava a cada
    # passada, oscilando em 8 cargas sem nunca convergir.
    # SAIDA DA REGUA ANTIGA em perna curta (EMBARQUES_RAIO_PERNA). Sem o lado da perna, a
    # saida gravada numa perna de 20 km e o ultimo ponto a 30 km da origem — ja em cima do
    # destino — e vira o PISO da chegada: a chegada verdadeira, que a regua nova enxerga, cai
    # antes dele e e descartada. Medido no lab de 25/09 (C-2026-000559: chegada provada pelo
    # aferidor, nunca gravada). Mesmo tratamento da correcao de carregamento acima: reescreve
    # a saida, e so a AUTOMATICA — saida digitada por pessoa nao se toca. Perna vazia fica de
    # fora: a janela dela e da rederivacao, e o motor nao escreve saida nela.
    _saida_perna = (_lado_mexeu and saida_auto and not vazia
                    and n_saida is not None and dsaida is not None
                    and n_saida < dsaida - timedelta(minutes=30))
    if _saida_perna:
        resumo['saida reescrita: lado da perna'] += 1
    _pisos = [x for x in (n_saida, None if _saida_perna else dsaida) if x is not None]
    piso = max(_pisos) if _pisos else t_org
    # E um TETO, simetrico do piso: a viagem nao pode ter chegada DEPOIS de a carreta ja
    # ter comecado outra. Sem ele a V-2026-000015 aceitava chegada em 01/09 numa viagem que
    # o manifesto seguinte encerrou em 27/08 — conclusao anterior a chegada, oscilando.
    teto = None
    if c1:
        _seg = [dt for dt, nm, i in prox.get(pl.mercosul(c1), []) if dt > dcarg and i != cid]
        if _seg:
            teto = datetime.combine(_seg[0], _time()) + timedelta(days=1)
    d_dst_validos = [(d, k, v) for d, k, v in d_dst
                     if (piso is None or d >= piso) and (teto is None or d <= teto)]
    n_cheg, como_cheg = (perto_com_parada(d_dst_validos, RAIO_CHEGADA, RAIO_METRO,
                                          exigir_parada=True)
                         if d_dst_validos else (None, None))

    # CARRETA DORMIDA — regua compartilhada com o aferidor (embarques_regua.chegada_emprestada)
    if sensor and sensor.startswith('carreta') and cav and dla is not None:
        _pcav = _pcav if _pcav is not None else serie(cav, ini, _fim_de(cav))
        if _pcav:
            _, _dcav, _ = _pontas(_pcav, ola, oln, dla, dln)
            _dcav = [(d, k, v) for d, k, v in _dcav
                     if (piso is None or d >= piso) and (teto is None or d <= teto)]
            _c2, _como2 = regua.chegada_emprestada(n_cheg, como_cheg, d_dst, _dcav)
            if _c2 != n_cheg:
                n_cheg, como_cheg = _c2, _como2
                resumo['chegada emprestada do cavalo (carreta dormida)'] += 1

            # SENSOR EMPRESTADO (aditivo, §item 2). A regra acima trata a carreta DORMIDA;
            # esta trata a carreta que fala pouco e mal. Mesmo principio: so preenche vazio
            # ou antecipa, nunca apaga o que a carreta afirmou.
            if SENSOR_CAVALO and _cav_vale and _dcav:
                _cc, _comocc = perto_com_parada(_dcav, RAIO_CHEGADA, RAIO_METRO,
                                                exigir_parada=True)
                if _cc is not None and (n_cheg is None
                                        or _cc < n_cheg - timedelta(minutes=30)):
                    resumo['chegada do cavalo: ' + ('preencheu' if n_cheg is None
                                                    else 'antecipou')] += 1
                    n_cheg, como_cheg = _cc, (_comocc or 'estrita') + '+cavalo'


    # GUARDA DE VELOCIDADE: o par saida/chegada tem de ser fisicamente possivel. Se implicar
    # mais de VEL_MAX_CRIVEL km/h medios, esses dois instantes nao descrevem a mesma viagem —
    # tenta a proxima chegada candidata e, se nenhuma servir, nao afirma chegada nenhuma.
    # Silencio continua sendo melhor que um numero bonito e errado.
    # A guarda VALIDA a chegada apurada; so procura substituta quando ela e implausivel.
    # Antes ela montava a lista de candidatas pelo raio estrito e trocava sempre que a
    # primeira candidata diferisse de `n_cheg` — o que descartava, POR CONSTRUCAO, toda
    # chegada derivada por outra regua: a de metropole (que vive fora do raio estrito) e a
    # 'presumida_silencio' (cujo ponto nao esta parado). Com a exigencia de parada de
    # 09/09/26 isso passou a morder muito mais. A C-2026-000684 e o caso: atravessou
    # Brasilia rodando, estacionou a 24,8 km, ganhou chegada de metropole — e a guarda a
    # matava sem que a velocidade tivesse nada de impossivel.
    # A DISTÂNCIA DO PAR (EMBARQUES_GUARDA_PONTO, 21/10/26). A conta usava a ROTA INTEIRA contra o intervalo saída →
    # chegada, mas a saída é a borda do raio de 30 km: em perna curta boa parte do caminho já foi feita e a velocidade
    # "implícita" inflava — 26 pernas vazias de 21–120 km empurradas (V-326 +12 h, V-263 +4 h) em 22/09–21/10. Com a
    # chave, a distância é a do PONTO da saída ao ponto da chegada × FATOR_ESTRADA, nunca maior que a rota.
    # O PAR QUE ATRAVESSA UM SALTO (EMBARQUES_GUARDA_SALTO, 21/10/26). Saída que é o último ponto de um trecho CONGELADO
    # (posição velha repetida, e depois um salto que o odômetro nega) não mede a partida: o veículo saiu durante o
    # congelamento. A guarda punia a chegada certa — C-2026-001704: Viana 07:49 congelada, chegada 15:40 (parado a
    # 1,5 km do cliente) empurrada para 18:10; 13 casos na janela, e nas 7 descartadas o aferidor acha a chegada (C3).
    # Com a chave, par com salto impossível entre os dois instantes não é julgado: a chegada fica, e o par impossível
    # aparece no aferidor (T5) — que é onde a saída errada tem de aparecer.
    _xy = None
    if GUARDA_PONTO and n_cheg and n_saida and dist_plan:
        _xy = {d: (la, ln) for d, la, ln, _v in pts}
        for d, la, ln, _v in (_pcav or []):
            _xy.setdefault(d, (la, ln))

    def _dist_par(t):
        if _xy is None:
            return float(dist_plan)
        a, b = _xy.get(n_saida), _xy.get(t)
        k = geocoding.km_entre(a[0], a[1], b[0], b[1]) if (a and b) else None
        return float(dist_plan) if k is None else min(float(dist_plan), k * FATOR_ESTRADA)

    def _atravessa_salto(t):
        _sp = sensor.split(':', 1)[1] if sensor else None
        if _pcav and n_saida not in {d for d, *_r in pts} and n_saida in {d for d, *_r in _pcav}:
            _sp = cav                                    # a saída veio do cavalo: o aparelho a examinar é ele
        if not _sp:
            return False
        cur.execute(f"""SELECT data_posicao, latitude, longitude, odometer FROM {fontes_gps.historico(cur)} h
                         WHERE placa = ANY(%s) AND data_posicao >= %s AND data_posicao <= %s ORDER BY data_posicao""",
                    (pl.grafias(str(_sp).strip().upper()), n_saida - timedelta(minutes=10), t))
        _raw = [{'data': d, 'lat': float(la), 'lng': float(lo), 'odometer': o}
                for d, la, lo, o in cur.fetchall() if la is not None and lo is not None]
        return any(regua.perna_impossivel(_raw[i - 1], _raw[i]) for i in range(1, len(_raw)))

    if n_cheg and n_saida and dist_plan:
        _h = (n_cheg - n_saida).total_seconds() / 3600.0
        if not (_h > 0 and _dist_par(n_cheg) / _h <= VEL_MAX_CRIVEL) and GUARDA_SALTO and _atravessa_salto(n_cheg):
            resumo['guarda de velocidade: par atravessa salto impossivel (chegada mantida)'] += 1
        elif not (_h > 0 and _dist_par(n_cheg) / _h <= VEL_MAX_CRIVEL):
            # Implausivel de verdade. So a chegada ESTRITA tem uma lista natural de
            # candidatas seguintes; nas outras, nao ha o que tentar — nao afirma nada.
            _ok = None
            if como_cheg == 'estrita':
                for _c in [d for d, k, v in d_dst_validos
                           if k <= RAIO_CHEGADA and parado(v)]:
                    _hh = (_c - n_saida).total_seconds() / 3600.0
                    if _hh > 0 and _dist_par(_c) / _hh <= VEL_MAX_CRIVEL:
                        _ok = _c
                        break
            if _ok:
                n_cheg, como_cheg = _ok, como_cheg + '+velocidade'
                resumo['guarda de velocidade: chegada recalculada'] += 1
            else:
                n_cheg, como_cheg = None, None
                resumo['guarda de velocidade: chegada descartada (impossivel)'] += 1

    # ── CHEGADA PELA PARADA DA GR (EMBARQUES_PARADAS_GR, 13/10/26 — item 2). A chegada do GPS E o 1o ponto
    # coletado: a coleta comecou com o caminhao ja no destino, e o carimbo e o de quando passamos a ver, nao o
    # de quando ele chegou (C-1426..1429: 7,8–14 h depois). A 1a parada da GR na cidade de destino entre a
    # saida e esse ponto e a chegada — onde as duas existem juntas, batem a 0–14 min (17 cargas). So antecipa.
    if (PARADAS_GR and n_cheg is not None and not vazia and sensor and sensor.startswith('cavalo') and cav
            and n_cheg <= pts[0][0] + timedelta(minutes=1) and fontes_gps.paradas_valem(cur, cav)):
        _c_gr = fontes_gps.chegada_pela_parada(cur, cav, dcid, duf, dcarg, piso, n_cheg,
                                               dist_km=dist_plan, vel_max=VEL_MAX_CRIVEL)
        if _c_gr and _c_gr < n_cheg:
            n_cheg, como_cheg = _c_gr, 'parada_gr'
            resumo['chegada pela parada da GR (coleta comecou no destino)'] += 1

    # ── ÂNCORA ANTES DA CONCLUSÃO (EMBARQUES_ANCORA_FECHA, 16/10/26): quando o cliente fecha a carga, a âncora tem de
    # existir antes da régua da conclusão. A MESMA conta do bloco do fim (que a reaproveita), com a saída que vai ficar
    # gravada. Destino em EMBARQUES_ANCORA_CIDADES_FORA (Uberlândia) não tem âncora.
    _anc_pre = None
    if ANCORA and _anc.fecha_ligado() and not vazia and dla is not None and cid in _ANC:
        _x = _ANC[cid]
        _sp = n_saida if (n_saida and (not dsaida or _saida_corrigida or _saida_perna)) else dsaida
        _c = {'id': cid, 'dcnpj': _x['dcnpj'], 'tomador': _x['tomador'], 'dcid': dcid, 'duf': duf,
              'dlat': float(dla), 'dlng': float(dln), 'carreg': dcarg, 'ocid': ocid, 'ouf': ouf, 'saida': _sp}
        if _anc.cidade_fora(dcid, duf):
            _anc_pre = (None, _anc.eventos(_c, pts, None))
        else:
            _a = _anc.ancora_da_carga(cur, _c)
            _anc_pre = (_a, _anc.eventos(_c, pts, _a))

    # ── ENTREGA: saiu do destino, ou ficou DWELL_H nele
    n_conc, n_motivo = None, None
    if n_cheg:
        depois = [(d, k) for d, k, v in d_dst_validos if d > n_cheg]
        # ── SAIDA DO DESTINO COERENTE (LAB 07/10/26) — atras de EMBARQUES_SAIDA_DESTINO_COERENTE.
        # A chegada pode vir do CAVALO (emprestada/antecipada) enquanto `depois` e a serie da
        # CARRETA. Se a carreta nunca esteve no destino (aparelho congelado a 549 km, C-1276),
        # o 1o ponto dela "fora do raio" vira "saiu do destino" 2 min depois de chegar.
        # Duas guardas: (1) chegada provada pelo cavalo -> a saida tambem e medida no cavalo;
        # (2) so sai do destino quem ESTEVE nele: a serie precisa ter ponto no raio de saida
        # depois da chegada e antes do ponto de saida.
        if regua.SAIDA_DESTINO_COERENTE and como_cheg and '+cavalo' in como_cheg and cav:
            _pc = _pcav if _pcav is not None else serie(cav, ini, _fim_de(cav))
            _, _dcv, _ = _pontas(_pc, ola, oln, dla, dln) if _pc else (None, [], None)
            _dep = [(d, k) for d, k, v in _dcv if d > n_cheg and (teto is None or d <= teto)]
            if _dep:
                depois = _dep
                resumo['saida do destino medida no cavalo (chegada era dele)'] += 1
        # o raio relativo a parada e o "so sai quem esteve" moram em embarques_regua.saida_do_destino —
        # o aferidor usa a mesma (13/10/26). Desligada, e o raio fixo de sempre.
        _kc = min((k for d, k, v in d_dst_validos if d >= n_cheg), default=None)
        saiu_dst, _raio_s, _dep2 = regua.saida_do_destino(depois, _kc)
        if _raio_s > RAIO_SAIDA_DESTINO:
            resumo['saida do destino: raio relativo a parada de metropole'] += 1
        if len(_dep2) != len(depois):
            resumo['saida do destino: pontos de quem nunca esteve la ignorados'] += 1
        depois = _dep2
        ultima = depois[-1][0] if depois else n_cheg
        # §4.3: "sai do destino OU fica 24 h nele" — o que vier PRIMEIRO. Ate 17/09/26 a saida
        # vencia sempre: carreta que descarregou e ficou 5 dias estacionada no patio (ou no
        # cliente esperando retorno) so concluia no dia em que saiu. Medido: 16 de 18 conclusoes
        # com mais de 30 h apos a chegada eram exatamente o instante da saida do raio (Brasilia,
        # Serra, Vila Velha, Uberlandia...), inflando duracao de viagem e a janela da jornada.
        if saiu_dst and (saiu_dst - n_cheg).total_seconds()/3600 <= DWELL_H:
            n_conc, n_motivo = saiu_dst, 'gps_saiu_do_destino'
        elif (ultima - n_cheg).total_seconds()/3600 >= DWELL_H:
            n_conc, n_motivo = n_cheg + timedelta(hours=DWELL_H), 'gps_dwell_destino'

    # ── CONCLUSÃO PELO CLIENTE (EMBARQUES_ANCORA_FECHA, 16/10/26). Com o cliente PROVADO a régua da cidade não decide:
    # a conclusão é a saída do cliente (sem voltar em 6 h) ou 24 h nele — e enquanto nenhuma das duas pode ser
    # afirmada, nada (a cidade fechava antes de chegar no cliente: posto à espera do agendamento a 15 km, cidade
    # vizinha — C-1577, C-1022, C-899; ou com o caminhão ainda descarregando). A conclusão pelo cliente que passaria do
    # começo da carga seguinte do veículo não vale (a carreta largada no cliente — C-821, C-851): fica a de sempre.
    _pelo_cliente = False
    if _anc_pre and _anc_pre[1].get('cliente_chegada_em'):
        _ca = _anc_pre[1]['cliente_chegada_em']
        _cc, _mc = _anc.conclusao_pelo_cliente(_anc_pre[1], _anc_pre[0], pts,
                                               fim_janela=_fim_de(sensor.split(':', 1)[1]), agora=HOJE)
        _lim_cli = regua.limite_conclusao(_por_veic, [pl.mercosul(p) for p in (c1, c2) if p]
                                          or ([pl.mercosul(cav)] if cav else []), dcarg, cid)
        if _cc is not None and _lim_cli and _cc > _lim_cli + timedelta(minutes=15):
            resumo['conclusao pelo cliente passaria da carga seguinte (ignorada)'] += 1
        elif _cc is not None:
            n_conc, n_motivo = _cc, _mc
            _pelo_cliente = True
            resumo['conclusao pelo cliente'] += 1
        else:
            # ainda não dá para afirmar pelo cliente: a régua da cidade vale como PROVISÓRIA, desde que não feche antes
            # de ele chegar no cliente (o posto à espera do agendamento). Sem isto a espera apagava a correção de hoje
            # (C-2026-000570 ficava na conclusão do worker; desligada, a "travada" a levava para a saída do destino).
            if n_conc is not None and n_conc < _ca:
                n_conc, n_motivo = None, None
            resumo['cliente provado: conclusao aguarda (saida em observacao ou < 24 h)'] += 1

    # ── SM DA INSIGNIA ENCERRADA E A PLACA MUDOU (06/10/26) — atrás de EMBARQUES_SM_ENCERRAMENTO.
    # As duas regras acima precisam VER um ponto depois da chegada. Carga rastreada pela
    # Insignia (o sensor é o cavalo, que a 3S não vê) perde o sinal quando a GR encerra a SM
    # no destino, e a carga ficava em `No destino` (ou `Aberta`) para sempre — 3 de 7 terceiros
    # no lab. Decisão do Gabriel: placa MUDA depois do encerramento conclui no FIM DE VIAGEM;
    # placa que continua posicionando segue a regra de hoje. A macro de chegada no destino
    # também vale como chegada quando o GPS não a marcou. Motivo próprio, `entregue_auto` FALSE:
    # é fim de viagem declarado, não entrega provada.
    # Perna vazia fica fora: ela não tem evento próprio (a janela é da rederivação) e a SM é
    # sempre da viagem CARREGADA — no lab a regra pegou a V-2026-000299 pela SM da C-1305.
    if not n_conc and not vazia and sensor and sensor.startswith('cavalo') and fontes_gps.encerramento_ligado():
        _enc = fontes_gps.encerramento_sm(cur, cav, dcarg, HOJE,
                                          dest=(dla, dln) if dla is not None else None,
                                          ate=_teto_veiculo(cav, dcarg, cid),
                                          origem=(ola, oln) if ola is not None else None)
        if _enc and (n_cheg or _enc['chegada']) and _enc['conclusao']:
            if not n_cheg:
                n_cheg, como_cheg = _enc['chegada'], 'macro_insignia'
                resumo['chegada declarada pela macro (Insignia)'] += 1
            n_conc, n_motivo = max(_enc['conclusao'], n_cheg), 'sm_encerrada'
            resumo['concluida: SM encerrada e placa muda'] += 1

    # ── manifesto novo da MESMA CARRETA encerra a anterior
    #
    # Ate 09/09/26 esta regra exigia `n_cheg` — prova de chegada por GPS. O efeito colateral
    # so aparece no apagao: sem feed, o motor fechava ZERO, enquanto o `fechar_pendentes` do
    # branch continuava fechando por documento. A secao 19.2 e literal sobre qual dos dois e
    # o comportamento desejado: *"o robo tem de seguir com as regras antigas, que decidem por
    # documento"*. Promover o motor a escritor unico sem isto seria regressao de robustez, e
    # apagao ja aconteceu uma vez (secao 19).
    #
    # E nao fere a regra de ouro: manifesto novo NAO E SILENCIO, e evento documental
    # positivo. Uma carreta carregada nao fica em dois lugares — quando ela sai de novo, a
    # viagem anterior acabou.
    #
    # O que muda e a FORCA da afirmacao, e ela passa a ser declarada no motivo (secao 4.2:
    # encerramento e entrega sao eventos diferentes):
    #
    #   manifesto_novo_carreta   a viagem acabou E o GPS provou a chegada ao destino
    #   manifesto_novo_sem_gps   a viagem acabou (documento), a ENTREGA nao esta provada
    #
    # Medido em ago+set: 38 das 39 cargas que o aferidor marca "fechada sem prova" (F1) tem
    # manifesto novo da mesma carreta. Elas nao deixam de ser entregas nao provadas — mas
    # deixam de ser encerramentos inexplicados, que sao coisas diferentes.
    # Com EMBARQUES_JANELA_VEICULO o "manifesto novo" vem do indice por veiculo: QUALQUER carreta da
    # carga em qualquer posicao (bitrem trocado, C-1254 -> C-1375), carga lancada a mao ou ja
    # ligada tambem contam; truck sem carreta usa o proprio veiculo (o cavalo nao, quando ha carreta:
    # cavalo que sai com outra carreta e desengate, a viagem da carreta continua).
    _doc_placas = [pl.mercosul(p) for p in (c1, c2) if p] or ([pl.mercosul(cav)] if cav else [])
    _doc_dia = regua.proxima_carga(_por_veic, _doc_placas, dcarg, cid)
    _lim_conc = regua.limite_conclusao(_por_veic, _doc_placas, dcarg, cid)
    if not n_conc and regua.JANELA_VEICULO:
        if _doc_dia:
            n_conc = datetime.combine(_doc_dia, _time())
            n_motivo = 'manifesto_novo_carreta' if n_cheg else 'manifesto_novo_sem_gps'
    elif not n_conc and c1:
        seg = [(dt, nm) for dt, nm, i in prox.get(pl.mercosul(c1), []) if dt > dcarg and i != cid]
        if seg:
            n_conc = datetime.combine(seg[0][0], _time())
            n_motivo = 'manifesto_novo_carreta' if n_cheg else 'manifesto_novo_sem_gps'

    # ── TERCEIRO MUDO NO DESTINO (EMBARQUES_TERCEIRO_MUDO_H, 30/11/26 — decisao do Gabriel). As regras de cima
    # precisam VER um ponto depois da chegada (24 h no destino, saiu dele) ou um documento (manifesto novo, SM).
    # O terceiro quase sempre perde o sinal quando a GR encerra a SM, raramente volta com manifesto nosso, e a
    # regra da SM falha quando o cavalo posiciona ainda que 1 h depois do encerramento (C-1774) ou quando a SM
    # nao e achada: em 30/11 havia 7 terceiros em `No destino` ha ate 48 dias (C-2026-001417). Com a CHEGADA
    # PROVADA e a ultima posicao ainda no destino, TERCEIRO_MUDO_H horas sem nenhuma posicao (carreta ou cavalo)
    # concluem no ultimo ponto visto la. Motivo proprio, `entregue_auto` FALSE: e fim de viagem, nao entrega
    # provada. So Terceiro: a carreta nossa que cala e defeito de rastreador (alerta), nao fim de viagem.
    if not n_conc and n_cheg and not vazia and TERCEIRO_MUDO_H > 0 and cid in _TERCEIRO:
        _no_dst = [(d, k) for d, k, v in d_dst_validos if d >= n_cheg]
        _ult_vista = max([p[0] for p in pts] + [p[0] for p in (serie(cav, ini, _fim_de(cav)) if cav else [])])
        if _no_dst and _no_dst[-1][1] <= RAIO_SAIDA_DESTINO and _ult_vista <= _no_dst[-1][0] + timedelta(minutes=1) \
                and (HOJE - _ult_vista).total_seconds() / 3600 >= TERCEIRO_MUDO_H:
            n_conc, n_motivo = _no_dst[-1][0], 'terceiro_mudo_no_destino'
            resumo[f'concluida: terceiro mudo no destino ({TERCEIRO_MUDO_H:.0f} h sem posicao)'] += 1
        elif _no_dst and (HOJE - _ult_vista).total_seconds() / 3600 >= TERCEIRO_MUDO_H:
            resumo['terceiro mudo: ultimo ponto fora do destino ou de outra placa (nao concluida)'] += 1

    # O manifesto nao tem hora, entao a data do seguinte vira 00:00 e pode cair ANTES da
    # chegada do mesmo dia. A viagem nao termina antes de chegar: o piso da conclusao e a
    # chegada. Travar aqui, na origem do calculo, e o que faz a passada ser idempotente.
    if n_conc and n_cheg and n_conc < n_cheg:
        n_conc = n_cheg

    # ── estado derivado. SILENCIO NUNCA E EVENTO.
    if n_conc:
        n_status = 'Entregue'
    elif n_cheg:
        n_status = 'No destino'
    elif n_saida:
        n_status = 'Em rota'
    else:
        n_status = status if status != 'Aberta' else 'Aberta'

    # Nunca reabrir: se o fato esta certo e o instante errado, corrige o instante.
    # Mas ENTREGUE sem prova de CHEGADA nao pode passar calado — a saida da origem nao prova
    # entrega nenhuma (foi o erro que deixava 18 cargas escaparem na 1a versao deste robo).
    if status == 'Entregue':
        n_status = 'Entregue'
        if not n_cheg and not motivo:
            n_motivo = 'sem_prova_revisar'              # sinaliza p/ humano, nao reabre
    # §25.3 — DESENGATADA (no destino) e afirmacao DOCUMENTAL: o cavalo ja saiu com outra
    # carreta. O GPS da carreta pode LEVAR a Entregue (24 h no destino, ou saiu de la), mas
    # nunca DEVOLVER a No destino/Em rota — senao o diario, que filtra por No destino, ve o
    # mesmo manifesto amanha e desengata de novo, e o par oscila (C-864: 13, 14 e 15/09).
    # No patio a carga nem chega aqui (SQL_NAO_ATIVA). Status so anda para a frente.
    if status == 'Desengatada' and n_status != 'Entregue':
        n_status = 'Desengatada'

    campos = {}
    # A correcao de carregamento PRECISA reescrever a saida JA GRAVADA. Sem isto ela so
    # muda o piso interno, a chegada cai fora dele e o efeito liquido e APAGAR chegada:
    # medido no lab, 24 correcoes nao chegavam ao banco e 5 chegadas eram perdidas.
    if n_saida and (_saida_corrigida or _saida_perna) and dsaida and n_saida != dsaida:
        campos['data_saida_real'] = n_saida
        campos['saida_auto'] = True
        campos['inicio_viagem'] = n_saida

    if n_saida and not dsaida:
        campos['data_saida_real'] = n_saida
        campos['saida_auto'] = True
    if n_saida and not inicio:
        campos['inicio_viagem'] = n_saida
    # SAIDA GRAVADA DEPOIS DE O VEICULO COMECAR OUTRA CARGA (EMBARQUES_JANELA_VEICULO, 13/10/26).
    # Nao e instante impreciso: e evento de outra viagem — a C-2026-001405 tinha como saida a
    # partida da C-1470 (09/10). O motor nunca apaga saida, entao sem isto a errada ficava de pe e
    # a coerencia empurrava a conclusao para ela. So a AUTOMATICA: saida digitada nao se toca.
    # Fica a saida que a janela da carga mostrar, ou nenhuma (silencio nao e evento).
    if (_teto_sensor and dsaida and saida_auto and not vazia and dsaida > _teto_sensor
            and 'data_saida_real' not in campos):
        campos['data_saida_real'] = n_saida
        campos['saida_auto'] = n_saida is not None
        if inicio == dsaida:
            campos['inicio_viagem'] = n_saida
        resumo['janela do veiculo: saida gravada era de carga seguinte (retratada)'] += 1
    # UMA fonte de verdade. Antes o robo so gravava a chegada quando o campo estava vazio e
    # respeitava a existente mesmo contradizendo o que ele apurou — a conclusao saia da SUA
    # chegada e a coerencia conferia contra a do BANCO, e 3 cargas ficavam oscilando para
    # sempre. Com prova propria, a dele manda; sem prova, nao mexe.
    if n_cheg and nolocal != n_cheg:
        # Sem tolerancia. Com folga de 1 h sobravam 4 cargas oscilando: o robo mantinha a
        # chegada do banco (24 min de diferenca) mas derivava a conclusao da SUA, que ficava
        # 24 min antes — e a coerencia, estrita, corrigia a cada passada. Tolerar na escrita
        # e ser estrito na conferencia nunca converge.
        campos['no_local_desde'] = n_cheg
        # A FONTE viaja com o instante. Gravar um sem o outro e o que obrigava aferidor e
        # tela a re-derivar a forca da afirmacao, cada um com a sua regua.
        campos['no_local_fonte'] = (como_cheg or '')[:32] or None
    elif nolocal and d_dst and ((piso and nolocal < piso) or (teto and nolocal > teto)
                                or (_teto_sensor and nolocal > _teto_sensor)):
        # A chegada guardada esta FORA da janela possivel da viagem (antes de sair, ou depois
        # de a carreta ja ter partido em outra). Nao e questao de o robo nao ter visto: e
        # impossivel. Apagar fecha o princípio de fonte unica — sem isso a regra de coerencia
        # segue comparando com um valor que o proprio robo ja rejeitou, e oscila.
        campos['no_local_desde'] = None
        campos['no_local_fonte'] = None
        resumo['chegada guardada fora da janela da viagem (apagada)'] += 1
    elif nolocal and como_cheg == 'passou_sem_parar':
        # PROVA POSITIVA de nao-chegada: esteve no raio, nunca parou, e seguiu viagem. Isso
        # nao e silencio — e evidencia contraria, e a fonte unica manda apagar. Se a carga
        # estiver 'Entregue', o bloco acima ja a marcou 'sem_prova_revisar' para o humano.
        campos['no_local_desde'] = None
        campos['no_local_fonte'] = None
        resumo['passou por perto sem parar — chegada apagada'] += 1
    if n_conc and not dconc:
        campos['data_conclusao'] = n_conc
        # `entregue_auto` significa ENTREGA PROVADA PELO GPS, e nao "o robo fechou". A
        # convencao e do `embarques_auto.encerrar`: *"fica em 'Entregue' com
        # entregue_auto=FALSE e encerrada_motivo != 'gps' [...] a coluna de motivo impede que
        # fechamento por regra se confunda com entrega provada por GPS"* — ate a confirmacao
        # manual da tela grava FALSE. Fechamento documental nao prova entrega nenhuma; marcar
        # TRUE ali publicaria como entrega verificada o que e so fim de viagem.
        campos['entregue_auto'] = bool(n_motivo and n_motivo.startswith('gps'))
    elif n_conc and dconc:
        erro_h = abs((dconc - n_conc).total_seconds())/3600
        # NAO REBAIXA PRECISAO. O manifesto nao tem hora (secao 18.1), entao a conclusao
        # documental e sempre 00:00 — precisao de DIA. Sobrescrever com ela um instante que
        # tem hora troca uma base melhor por uma resolucao pior, e foi assim que nasceram as
        # 37 conclusoes em meia-noite da secao 15.2. Medido: sem esta guarda, a regra
        # documental de 09/09/26 criaria 23 meia-noites novas de uma vez.
        # A discordancia nao some — ela vira achado do aferidor (F3), que e onde deve estar.
        _dia = n_motivo in ('manifesto_novo_sem_gps', 'manifesto_novo_carreta')
        _tem_hora = dconc.time() != _time()
        # CONCLUSAO TRAVADA NA CHEGADA (LAB 07/10/26) — atras de EMBARQUES_CONCLUSAO_TRAVADA.
        # A coerencia trava a conclusao na chegada quando a chegada anda para frente e ainda nao
        # ha conclusao derivada; depois, a de 24 h no destino difere EXATAMENTE 24 h e a guarda
        # acima (> 24) nunca a reescreve. Conclusao a menos de 1 h da chegada e a assinatura;
        # medido no lab de 07/10: 43 de 45 eram prematuras (o veiculo ficou 3 a 48 h no destino).
        _travada = (os.getenv('EMBARQUES_CONCLUSAO_TRAVADA', 'false').lower() in ('1', 'true', 'sim')
                    and nolocal is not None and dconc is not None and not _dia
                    and timedelta(0) <= dconc - nolocal < timedelta(hours=1)
                    and n_conc - dconc > timedelta(hours=1))
        # CONCLUSAO GRAVADA DEPOIS DE O VEICULO COMECAR OUTRA CARGA (EMBARQUES_JANELA_VEICULO, 13/10/26).
        # Nao e precisao a preservar: e o instante de outra viagem (C-1187 concluida em 10/10 numa
        # carga de 26/09, junto com a saida errada; C-1254 com a chegada da C-1375). A guarda de
        # precisao abaixo nao vale para valor impossivel. So troca se a derivada couber na janela.
        # 15 min de tolerancia: a meia-noite documental chega com minutos de deriva (C-681: 10/09 00:05
        # contra o teto de 10/09 00:00) e nao e evidencia de outra viagem.
        _fora_veic = bool(_lim_conc and dconc > _lim_conc + timedelta(minutes=15) and n_conc <= _lim_conc)
        # PERMANENCIA DA CHEGADA VELHA (EMBARQUES_PARADAS_GR, 13/10/26). A chegada foi antecipada pela parada
        # da GR, e a conclusao gravada era "chegada VELHA + 24 h" (o 1o ponto coletado + 24 h). Nao e precisao a
        # preservar: e um instante derivado de uma chegada que deixou de valer. C-2026-001428: chegada 14 h
        # antes, conclusao presa em 09/10 12:23 pela guarda de 24 h, e o aferidor acusava F3.
        _dwell_velho = (PARADAS_GR and como_cheg == 'parada_gr' and nolocal is not None
                        and motivo == 'gps_dwell_destino' and n_conc != dconc
                        and abs(dconc - (nolocal + timedelta(hours=DWELL_H))) <= timedelta(minutes=1))
        # CONCLUSÃO PELO CLIENTE (EMBARQUES_ANCORA_FECHA): é a entrega provada no lugar dela — reescreve a gravada pela
        # régua da cidade (fechou antes de chegar no cliente, ou com ele ainda descarregando, ou horas depois de ele já
        # ter saído). Carga editada à mão (por pessoa) não se toca.
        _cli = (_pelo_cliente and abs((dconc - n_conc).total_seconds()) > 15 * 60
                and not _editada_a_mao(cur, cid))
        if _cli:
            campos['data_conclusao'] = n_conc
            resumo['conclusao pelo cliente: reescrita'] += 1
        elif _travada:
            campos['data_conclusao'] = n_conc
            resumo['conclusao travada na chegada: reescrita'] += 1
        elif _fora_veic:
            campos['data_conclusao'] = n_conc
            resumo['janela do veiculo: conclusao gravada era de carga seguinte (reescrita)'] += 1
        elif _dwell_velho:
            campos['data_conclusao'] = n_conc
            resumo['conclusao era a permanencia da chegada velha (parada da GR): reescrita'] += 1
        elif erro_h > 24 and not (_dia and _tem_hora):     # recorte errado: corrige o instante
            campos['data_conclusao'] = n_conc
        elif erro_h > 1 and os.getenv('EMBARQUES_LAB_MEDIR_CONCLUSAO', 'false').lower() in ('1', 'true', 'sim'):
            # so medicao (LAB 07/10/26): a regua deriva outra conclusao, mas a guarda de 24 h nao reescreve
            resumo['conclusao derivada difere 1-24 h da gravada (NAO reescrita)'] += 1
            detalhe.append({'carga': num, 'status_antes': status, 'status_depois': status, 'sensor': sensor,
                            'chegada': str(n_cheg)[:16] if n_cheg else '', 'como': como_cheg or '',
                            'saida': str(n_saida)[:16] if n_saida else '',
                            'conclusao': f'{str(n_conc)[:16]} (gravada {str(dconc)[:16]})',
                            'motivo': (n_motivo or '') + ' [so medicao]', 'campos': ''})

    # ── COERENCIA TEMPORAL: saida <= chegada <= conclusao. Nao e refinamento, e o que
    # impede a tela de montar janela negativa — o trajeto de carga entregue vai ate a
    # data_conclusao, entao conclusao anterior a saida zera o "km percorrido" no mapa.
    # (Foi o que aconteceu em 9 cargas na 1a rodada deste robo.)
    ref_saida = campos.get('data_saida_real', dsaida)
    ref_cheg = campos.get('no_local_desde', nolocal)
    ref_conc = campos.get('data_conclusao', dconc)
    # `max`, nao `or` — e so grava se MUDAR. As duas coisas sao o mesmo conserto, feito em
    # producao em 09/09/26 depois de o robo oscilar em 8 cargas (225 -> 8 -> 8, sempre as
    # MESMAS oito, sempre em `data_conclusao`).
    #
    # O `or` escolhia `n_conc` mesmo quando ele era ANTERIOR a `ref_cheg`, entao a escrita
    # nao resolvia a condicao e ela disparava de novo na passada seguinte, para sempre.
    # Existe uma trava antes disso (`if n_conc and n_cheg and n_conc < n_cheg: n_conc =
    # n_cheg`), mas ela compara com a chegada DERIVADA; quando o robo nao deriva chegada e o
    # `ref_cheg` cai na GRAVADA, a trava nao pega. Foi o caso dessas 8.
    #
    # `max` garante que o valor escrito satisfaz a invariante (conclusao >= chegada >= saida),
    # e o `!=` impede a escrita no-op que fazia a carga contar como alterada em toda rodada.
    # Oscilacao e bug, nao convergencia (secao 20.6) — e esta foi a segunda vez no dia que o
    # bug era um escritor meu que nao fechava o proprio ciclo.
    if ref_conc and ref_cheg and ref_conc < ref_cheg:
        _novo = max(x for x in (n_conc, ref_cheg) if x is not None)
        if _novo != ref_conc:
            campos['data_conclusao'] = _novo
            resumo['coerencia: conclusao anterior a chegada'] += 1
    elif ref_conc and ref_saida and ref_conc < ref_saida:
        _novo = max(x for x in (n_conc, ref_cheg, ref_saida) if x is not None)
        if _novo != ref_conc:
            campos['data_conclusao'] = _novo
            resumo['coerencia: conclusao anterior a saida'] += 1
    # A saida GUARDADA tambem entra na guarda de velocidade. O robo so preenchia saida vazia,
    # entao um par impossivel vindo de producao sobrevivia: 12 cargas seguiam com T5 depois de
    # a guarda ja rodar. Se a guardada e impossivel e a apurada e possivel, a apurada manda.
    if ref_saida and ref_cheg and dist_plan and ref_cheg > ref_saida:
        _h = (ref_cheg - ref_saida).total_seconds() / 3600.0
        if _h > 0 and float(dist_plan) / _h > VEL_MAX_CRIVEL and n_saida and n_saida != ref_saida:
            _h2 = (ref_cheg - n_saida).total_seconds() / 3600.0
            if _h2 > 0 and float(dist_plan) / _h2 <= VEL_MAX_CRIVEL:
                campos['data_saida_real'] = n_saida
                campos['inicio_viagem'] = n_saida
                ref_saida = n_saida
                resumo['guarda de velocidade: saida guardada era impossivel'] += 1

    if ref_cheg and ref_saida and ref_cheg < ref_saida:
        # nao ha chegada valida antes da saida: descarta a chegada em vez de mentir
        campos['no_local_desde'] = None
        campos['no_local_fonte'] = None
        resumo['coerencia: chegada anterior a saida (descartada)'] += 1
    # A fonte pode mudar SEM o instante mudar: a regua reclassificou a mesma chegada (de
    # 'presumida_silencio' para 'estrita', por exemplo, quando o backfill trouxe o ponto
    # parado que faltava). Sem esta linha o campo congelaria na primeira gravacao.
    # ROTULO ESTAVEL (EMBARQUES_ROTULO_ESTAVEL, 13/10/26): "metropole(55km/2h)" leva as HORAS de
    # permanencia medidas ate o fim da janela, que cresce a cada refresh — a C-2026-001525 ganhou 12
    # linhas de log em 2 dias ("2h" -> "6h" -> ... -> "32h") sem nenhum evento mudar. So as horas
    # mudarem nao reescreve; tipo ou km mudarem, sim.
    if n_cheg and 'no_local_fonte' not in campos:
        _f = (como_cheg or '')[:32] or None
        if _f != nolocal_fonte and not (ROTULO_ESTAVEL and _sem_horas(_f) == _sem_horas(nolocal_fonte)):
            campos['no_local_fonte'] = _f
    if n_status != status:
        campos['status'] = n_status
    # O rotulo acompanha a conclusao: se o instante foi reescrito, o motivo antigo mentia
    # (havia 'gps_dwell_destino' em conclusoes que eram a saida do raio, 17/09/26).
    if n_motivo and (not motivo or ('data_conclusao' in campos and n_motivo != motivo)):
        campos['encerrada_motivo'] = n_motivo

    # ── DONO DA JANELA. A perna vazia NAO tem evento proprio: a janela dela e, por
    # definicao, o intervalo entre o fim da carga A e o inicio da carga B da mesma carreta.
    # Quem a deriva e o `_rederivar_vazias.py`; o motor so apura o que acontece DENTRO dela
    # (chegada, status).
    #
    # Sem esta regra os dois viram escritores do mesmo campo e oscilam para sempre: medido em
    # 09/09/26, motor e rederivacao trocavam as MESMAS 13 pernas a cada passada, uma
    # desfazendo a outra. Oscilacao e bug, nao convergencia (secao 20.6) — e desta vez o bug
    # foi criar um segundo escritor, que e exatamente o defeito que a secao 21.2 diagnosticou
    # no par worker/robo. Um campo, um dono.
    if vazia:
        # O motivo acompanha a conclusao: se ela nao e do motor, o rotulo tambem nao (V-2026-000354
        # no lab de 13/10 trocava 'gps_dwell_destino' por 'manifesto_novo_carreta' mantendo a
        # conclusao da rederivacao). Atras da chave, para nao mexer no que roda hoje.
        if regua.JANELA_VEICULO and 'data_conclusao' in campos and 'encerrada_motivo' in campos:
            del campos['encerrada_motivo']
        for _k in ('data_saida_real', 'inicio_viagem', 'data_conclusao', 'data_carregamento',
                   'saida_auto', 'entregue_auto'):
            if _k in campos:
                del campos[_k]
                resumo['vazia: janela e da rederivacao, nao do motor'] += 1

        # ── E "DENTRO DELA" PRECISA SER IMPOSTO, NAO SO PROMETIDO (10/09/2026).
        #
        # A regra acima entrega a JANELA para a rederivacao, mas deixava a CHEGADA passar
        # sem conferir se ela cai dentro dessa janela. E ela nem sempre cai: a
        # V-2026-000106 saiu daqui com `no_local_desde` em 13/08 19:29 para uma perna que
        # termina em 04/08 15:26 — uma chegada NOVE DIAS depois de a perna ter acabado. O
        # aferidor pegou na hora (T2, conclusao anterior a chegada), e era o motor apurando
        # fora do intervalo que ele mesmo declara respeitar.
        #
        # Isto tambem e o que produzia o desacordo com a rederivacao: medido antes do
        # conserto, o motor tinha 7 escritas pendentes, TODAS de perna vazia e todas neste
        # campo, sendo 4 reescrevendo com valor diferente o que o proprio "Robo atemporal"
        # ja gravara (uma querendo por NULL por cima). A janela e movel — ela pertence a
        # rederivacao — entao uma chegada derivada sem amarra na janela muda toda vez que a
        # janela muda, e o par nunca assenta.
        #
        # Fora da janela o campo nao e apurado — e, se ja houver valor gravado fora dela, ele
        # e RETRATADO. Descartar a escrita nova nao basta: a V-2026-000106 ja carregava o
        # 13/08 no banco, e so nao escrever de novo deixaria a afirmacao errada de pe para
        # sempre. Retratar nao e palpite: e desafirmar o que nao tem lastro, o mesmo criterio
        # do "—" da secao 12.13. Para a perna, o motor e o unico escritor deste campo (a
        # rederivacao nao o toca e o worker so processa Aberta/Em rota/No destino), entao
        # nao ha com quem brigar.
        _ini_j = campos.get('data_saida_real', dsaida) or campos.get('inicio_viagem', inicio)
        _fim_j = campos.get('data_conclusao', dconc)
        _cheg_j = campos.get('no_local_desde', nolocal)
        _fora = _cheg_j is not None and ((_ini_j and _cheg_j < _ini_j)
                                         or (_fim_j and _cheg_j > _fim_j))
        if _fora:
            campos.pop('no_local_fonte', None)
            if nolocal is not None:
                campos['no_local_desde'] = None       # retrata o que esta gravado
                if nolocal_fonte is not None:
                    campos['no_local_fonte'] = None
                resumo['vazia: chegada fora da janela — RETRATADA'] += 1
            else:
                campos.pop('no_local_desde', None)
                resumo['vazia: chegada fora da janela — nao apurada'] += 1

    # A FONTE da saida viaja com o instante, como a da chegada (`no_local_fonte`): 'parada_gr' quando o
    # instante gravado e o da GR; NULL quando outra regua o reescreve (EMBARQUES_PARADAS_GR, 13/10/26).
    if PARADAS_GR and 'data_saida_real' in campos:
        _sf = 'parada_gr' if (_saida_gr is not None and campos['data_saida_real'] == _saida_gr) else None
        if _sf != saida_fonte:
            campos['saida_fonte'] = _sf

    # ── ÂNCORA (EMBARQUES_ANCORA): os três campos novos e a âncora usada, pela MESMA série da carga (a do sensor,
    # já descongelada) e a partir da saída que fica gravada. Perna vazia não tem cliente. Só escreve o que mudou.
    if ANCORA and not vazia and dla is not None and cid in _ANC:
        _x = _ANC[cid]
        _c = {'id': cid, 'dcnpj': _x['dcnpj'], 'tomador': _x['tomador'], 'dcid': dcid, 'duf': duf,
              'dlat': float(dla), 'dlng': float(dln), 'carreg': dcarg, 'ocid': ocid, 'ouf': ouf,
              'saida': campos.get('data_saida_real', dsaida)}
        # já calculada antes da conclusão (EMBARQUES_ANCORA_FECHA) — a mesma, para o campo e a conclusão não divergirem;
        # destino em EMBARQUES_ANCORA_CIDADES_FORA (Uberlândia, 16/10/26) fica sem âncora e sem os campos do cliente
        if _anc_pre is not None:
            _a, _ev_a = _anc_pre
        else:
            _a = None if _anc.cidade_fora(dcid, duf) else _anc.ancora_da_carga(cur, _c)
            _ev_a = _anc.eventos(_c, pts, _a)
        _novo = dict(_ev_a,
                     ancora_tipo=_a['tipo'] if _a else None,
                     ancora_lat=round(_a['lat'], 6) if _a else None,
                     ancora_lng=round(_a['lng'], 6) if _a else None)
        _estavel = (ANCORA_ESTAVEL and _a is not None and _x.get('ancora_tipo') == _a['tipo']
                    and _x.get('ancora_lat') is not None and _x.get('ancora_lng') is not None
                    and _anc.km(float(_x['ancora_lat']), float(_x['ancora_lng']), _a['lat'], _a['lng']) * 1000
                    <= ANCORA_TOL_M)
        for _k, _v in _novo.items():
            if _estavel and _k in ('ancora_lat', 'ancora_lng'):
                continue
            _atual = _x.get(_k)
            if _k in ('ancora_lat', 'ancora_lng') and _atual is not None:
                _atual = round(float(_atual), 6)
            if _v != _atual:
                campos[_k] = _v
                resumo[f'ancora: {_k}'] += 1

    if campos:
        mudancas.append((cid, num, campos, sensor, como_cheg))
        for k in campos:
            resumo[f'campo: {k}'] += 1
        detalhe.append({
            'carga': num, 'status_antes': status, 'status_depois': n_status,
            'sensor': sensor, 'chegada': str(n_cheg)[:16] if n_cheg else '',
            'como': como_cheg or '', 'saida': str(n_saida)[:16] if n_saida else '',
            'conclusao': str(n_conc)[:16] if n_conc else '', 'motivo': n_motivo or '',
            'campos': ','.join(sorted(campos)),
        })
        resumo['CARGAS ALTERADAS'] += 1
    else:
        resumo['ja estava correta'] += 1

print(f'ROBO ATEMPORAL — {len(CARGAS)} cargas entre {A.desde} e {A.ate}'
      f'{" (inclui lancadas a mao)" if A.tudo else " (so as do robo)"}')
print(f'{"[DRY-RUN] " if not A.aplicar else ""}janela de evidencia: {JANELA_FUTURO_D} dias\n')
for k, v in sorted(resumo.items(), key=lambda x: (not x[0].startswith('CARGAS'), -x[1])):
    print(f'   {k:<42} {v:>4}')

trans = Counter((d['status_antes'], d['status_depois']) for d in detalhe if 'status' in d['campos'])
if trans:
    print('\nTRANSICOES DE STATUS')
    for (a, b), n in trans.most_common():
        print(f'   {a:<14} -> {b:<14} {n:>4}')
mot = Counter(d['motivo'] for d in detalhe if d['motivo'])
if mot:
    print('\nMOTIVO DO FECHAMENTO')
    for m, n in mot.most_common():
        print(f'   {m:<26} {n:>4}')
como = Counter(d['como'].split('(')[0] for d in detalhe if d['como'])
if como:
    print('\nCOMO A CHEGADA FOI PROVADA')
    for m, n in como.most_common():
        print(f'   {m:<26} {n:>4}')

with open(A.csv, 'w', newline='', encoding='utf-8-sig') as f:
    w = csv.DictWriter(f, ['carga', 'status_antes', 'status_depois', 'sensor', 'saida',
                           'chegada', 'como', 'conclusao', 'motivo', 'campos'], delimiter=';')
    w.writeheader(); w.writerows(detalhe)
print(f'\n-> {A.csv} ({len(detalhe)} cargas)')

if not A.aplicar:
    print('\n[DRY-RUN] nada gravado. Use --aplicar para gravar.')
    cn.close(); sys.exit(0)

n = 0
for cid, num, campos, sensor, como in mudancas:
    cur.execute("""SELECT status,data_saida_real,inicio_viagem,no_local_desde,data_conclusao,
                          encerrada_motivo,saida_auto,entregue_auto,no_local_fonte"""
                + (',saida_fonte' if PARADAS_GR else '')
                + (''.join(',' + k for k in _anc.CAMPOS) if ANCORA else '') + """
                     FROM embarques_cargas WHERE id=%s""", (cid,))
    antes = dict(zip(['status', 'data_saida_real', 'inicio_viagem', 'no_local_desde',
                      'data_conclusao', 'encerrada_motivo', 'saida_auto', 'entregue_auto',
                      'no_local_fonte'] + (['saida_fonte'] if PARADAS_GR else [])
                     + (list(_anc.CAMPOS) if ANCORA else []),
                     cur.fetchone()))
    sets = ', '.join(f'{k}=%s' for k in campos)
    cur.execute(f"UPDATE embarques_cargas SET {sets}, atualizado_em=NOW() WHERE id=%s",
                list(campos.values()) + [cid])
    for k, v in campos.items():
        cur.execute("""INSERT INTO embarques_cargas_log
                          (carga_id,campo,valor_anterior,valor_novo,usuario_nome,editado_em)
                       VALUES (%s,%s,%s,%s,%s,NOW())""",
                    (cid, k, str(antes.get(k)) if antes.get(k) is not None else None, str(v), AUTOR))
    n += 1
cn.commit()
print(f'\nGRAVADO: {n} cargas atualizadas + log de auditoria em cada campo.')
cn.close()
