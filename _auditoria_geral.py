# -*- coding: utf-8 -*-
"""AUDITORIA GERAL — roda em TODA a base o que ate agora se fazia abrindo carga a carga.

Motivo de existir: a auditoria anterior fazia UMA pergunta ("chegou antes de fechar?") e por
isso dizia "176 OK" enquanto uma inspecao visual achava defeito em quase toda carga aberta.
Aqui cada carga passa por uma BATERIA de invariantes, e qualquer um que falhe vira achado.

Cada achado tem codigo, gravidade e uma frase que diz o que esta errado E como se prova.

  SENSOR      quem mede a viagem existe e fala?
  VINCULO     o documento bate com a realidade fisica?
  CICLO       saida/chegada foram registradas quando o GPS mostra?
  FECHAMENTO  fechou com prova? no instante certo? deixou de fechar?
  DOCUMENTO   rota, manifesto, campos de apoio

Tolerancia de metropole: chegada tambem vale se a carreta PAROU >= PARADA_MIN_H dentro de
RAIO_METRO do centroide — o CD fica fora do raio de 20 km em regiao metropolitana.

    python -X utf8 _auditoria_geral.py                    # agosto+setembro
    python -X utf8 _auditoria_geral.py --desde 2026-08-01 --ate 2026-09-08
    python -X utf8 _auditoria_geral.py --csv saida.csv
Nao grava nada no banco.
"""
import os, sys, csv, argparse
from collections import defaultdict, Counter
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
import geocoding
import embarques_regua as regua, placas as pl
import fontes_gps

# A REGUA E IMPORTADA, nao copiada: aferidor e motor tem de decidir chegada do MESMO jeito.
# Enquanto cada um tinha a sua, o placar F1 oscilou 13 -> 32 -> 17 -> 38 (secao 20.6).
from embarques_regua import (chegada, perto_com_parada, parado, RAIO_CHEGADA, RAIO_METRO,
                             PARADA_MIN_H, RAIO_ORIGEM, PARADO_KMH, JANELA_EVIDENCIA_D)
TOL_H = 12.0             # manifesto nao tem hora: 00:00 vira tolerancia
DWELL_H = 24.0           # regra de entrega por permanencia
GAP_ALERTA_H = 24.0      # buraco de sinal que compromete o julgamento
PARADA_ABERTA_D = 5      # carga aberta sem sair da origem ha N dias
HORIZONTE_D = 14         # depois disso a evidencia nao muda mais
VEL_MAX_CRIVEL = 100.0   # km/h medios: acima disso o par saida/chegada nao descreve a viagem
PARADAS_GR = fontes_gps.paradas_gr_ligado()   # saida/chegada pela parada da GR (13/10/26) — a regua do motor
# o sensor emprestado do cavalo — a MESMA chave e o mesmo fator do motor (_robo_atemporal, 23/09/26)
SENSOR_CAVALO = os.getenv('EMBARQUES_SENSOR_CAVALO', 'false').lower() in ('1', 'true', 'sim')
SENSOR_CAVALO_FATOR = float(os.getenv('EMBARQUES_SENSOR_CAVALO_FATOR', '3'))

ap = argparse.ArgumentParser()
ap.add_argument('--desde', default='2026-08-01')
ap.add_argument('--ate', default='2026-09-08')
ap.add_argument('--csv', default='_auditoria_geral.csv')
A = ap.parse_args()
HOJE = datetime.now(timezone.utc).replace(tzinfo=None)   # as posicoes sao UTC (§10); now() local abria um buraco de 3 h no lab (Windows/BRT)

cn = psycopg2.connect(host=os.getenv('DB_HOST'), port=os.getenv('DB_PORT'), dbname=os.getenv('DB_NAME'),
                      user=os.getenv('DB_USER'), password=os.getenv('DB_PASSWORD'))
cur = cn.cursor()
import embarques_continuacao as _ec
import embarques_ancora as _anc

cur.execute("""SELECT c.id,c.numero,c.status,c.encerrada_motivo,COALESCE(c.entregue_auto,FALSE),
                      COALESCE(c.saida_auto,FALSE),c.data_carregamento,c.data_saida_real,
                      c.inicio_viagem,c.no_local_desde,c.data_conclusao,c.origem_cidade,
                      c.origem_latitude,c.origem_longitude,c.cavalo_placa,c.carreta1_placa,
                      c.carreta2_placa,c.manifesto_origem,COALESCE(c.viagem_vazia,FALSE),
                      c.rota_planejada_polyline IS NOT NULL,COALESCE(c.criada_por_robo,FALSE),
                      """ + ('c.continua_em, c.desengate_local,' if _ec.ativo(cur) else 'NULL::int, NULL::text,') + """
                      c.distancia_planejada_km,
                      d.cidade,d.uf,d.latitude,d.longitude,c.no_local_fonte,c.origem_uf
                 FROM embarques_cargas c
                 LEFT JOIN embarques_cargas_destinos d ON d.carga_id=c.id
                      AND d.ordem=(SELECT MIN(ordem) FROM embarques_cargas_destinos x WHERE x.carga_id=c.id)
                WHERE c.data_carregamento BETWEEN %s AND %s
                ORDER BY c.data_carregamento, c.id""", (A.desde, A.ate))
CARGAS = cur.fetchall()

# indice: proxima carga de cada placa (serve de "manifesto novo", ja que 1 carga = 1 manifesto)
prox_carreta, prox_cavalo = defaultdict(list), defaultdict(list)
# Carga CANCELADA nao e "manifesto novo": o motor nem a le (o SELECT dele tem status <> 'Cancelada'), entao o
# teto dele nunca para nela. Com a reemissao tardia (13/10/26) a B cancelada fica DEPOIS da A, e o teto daqui
# cortava a janela da A no dia da B — C-2026-001417 com a chegada de 11/10 (metropole) contra 13/10 (estrita)
# do motor, e um F4 fantasma. Atras da chave, para o E0 seguir byte a byte.
_sem_cancelada = _ec.reemissao_tardia_ligada()
for r in CARGAS:
    if r[18]:
        continue
    if _sem_cancelada and r[2] == 'Cancelada':
        continue
    if r[15]:
        prox_carreta[pl.mercosul(r[15])].append((r[6], r[1]))
    if r[14]:
        prox_cavalo[pl.mercosul(r[14])].append((r[6], r[1]))
for d in (prox_carreta, prox_cavalo):
    for k in d:
        d[k].sort()

# A evidência da carga termina na próxima carga do MESMO VEÍCULO (EMBARQUES_JANELA_VEICULO,
# 13/10/26) — a mesma régua do motor (embarques_regua), senão os dois discordam para sempre.
_por_veic = {}
if regua.JANELA_VEICULO:
    cur.execute(regua.SQL_CARGAS_POR_VEICULO, (A.desde,))
    _por_veic = regua.indice_por_veiculo(cur.fetchall(), pl.mercosul)

_cache = {}
def pontos(placa, ini, fim):
    if not placa:
        return []
    k = (pl.mercosul(placa), ini, fim)
    if k in _cache:
        return _cache[k]
    cur.execute(f"""SELECT data_posicao,latitude,longitude,velocidade,odometer
                     FROM {fontes_gps.historico(cur)} h
                    WHERE placa=ANY(%s) AND data_posicao>=%s AND data_posicao<%s
                    ORDER BY data_posicao""",
                (pl.grafias(str(placa).strip().upper()), ini, fim))
    # posicao falsa nao e evidencia (§23.3) — mesma regua do mapa e do KPI
    _brutos = [(d, float(la), float(ln), v, o) for d, la, ln, v, o in cur.fetchall() if la is not None and ln is not None]
    _limpos = regua.sem_posicao_falsa(_brutos)
    cur_rows = _limpos
    v = cur_rows
    _cache[k] = v
    return v

def dists(pts, lat, lng, outra=None):
    """(instante, km ate o alvo, velocidade). A VELOCIDADE viaja junto desde 09/09/26:
    sem ela nao da para separar "chegou e parou" de "cruzou a borda do anel a 80 km/h".
    `outra` = (lat, lng) da OUTRA ponta da perna: aplica o lado da perna, a MESMA regua do
    motor (embarques_regua.lado). Chave desligada: distancia crua, como sempre."""
    out = []
    for d, la, ln, vel in pts:
        k = geocoding.km_entre(la, ln, lat, lng)
        if k is not None:
            if outra is not None:
                k = regua.lado(k, geocoding.km_entre(la, ln, outra[0], outra[1]))
            out.append((d, k, vel))
    return out


achados = []
def add(num, cod, grav, msg, extra=''):
    achados.append({'carga': num, 'codigo': cod, 'gravidade': grav, 'achado': msg, 'prova': extra})

for (cid, num, status, motivo, auto, saida_auto, dcarg, dsaida, inicio, nolocal, dconc,
     ocid, ola, oln, cav, c1, c2, man, vazia, tem_rota, robo, cont_em, des_local, dist_plan, dcid, duf, dla, dln,
     nolocal_fonte, ouf) in CARGAS:

    base = datetime.combine(dcarg, _time()) - timedelta(hours=12)
    # MESMA janela do motor (_robo_atemporal.JANELA_FUTURO_D). Enquanto o auditor cortava em
    # conclusao+2d e o motor varria carregamento+20d, os dois liam series diferentes e
    # discordavam para sempre: o motor gravava uma chegada que o auditor nao encontrava.
    fim = min(HOJE, datetime.combine(dcarg, _time()) + timedelta(days=JANELA_EVIDENCIA_D))
    ativo = status in ('Aberta', 'Em rota', 'No destino', 'Desengatada')
    # §24 — a ligacao (`continua_em`) torna a carga terminal, seja qual for a palavra; e
    # `Desengatada` no PATIO sem ligacao e a pendencia nova: carreta carregada esperando cavalo.
    if cont_em is not None or status == 'Continuada':
        ativo = False
    idade_d = (HOJE - datetime.combine(dcarg, _time())).days
    if status == 'Desengatada' and cont_em is None and des_local == 'patio' and idade_d >= 3:
        add(num, 'X1', 'alta', f'DESENGATADA NO PATIO ha {idade_d} d sem continuacao — carreta carregada esperando cavalo (ou carreta muda)')

    # ── COERENCIA TEMPORAL — nao depende de GPS, e aritmetica de datas, mas era o que
    # obrigava a abrir carga por carga: o mapa monta o trajeto ate a data_conclusao, entao
    # conclusao anterior a saida da janela negativa e o painel mostra "KM percorridos 0.0"
    # com o caminhao visivelmente do outro lado do pais.
    if nolocal and dsaida and nolocal < dsaida:
        add(num, 'T1', 'alta',
            f'chegada ({str(nolocal)[:16]}) ANTERIOR a saida ({str(dsaida)[:16]}) — impossivel')
    if dconc and nolocal and dconc < nolocal:
        add(num, 'T2', 'alta',
            f'conclusao ({str(dconc)[:16]}) ANTERIOR a chegada ({str(nolocal)[:16]})')
    if dconc and dsaida and dconc < dsaida:
        add(num, 'T3', 'alta',
            f'conclusao ({str(dconc)[:16]}) ANTERIOR a saida ({str(dsaida)[:16]}) — '
            f'a janela do trajeto fecha vazia e o km zera na tela')
    if dconc and dconc.date() < dcarg:
        add(num, 'T4', 'alta', f'conclusao ({str(dconc)[:10]}) ANTERIOR ao carregamento ({dcarg})')
    # T5 — VELOCIDADE IMPLICITA. O par saida/chegada define uma velocidade media; se ela
    # for impossivel para um caminhao, um dos dois instantes esta errado. Pega o que nenhuma
    # regra geometrica pega: a C-2026-000642 tinha saida 13:41 e chegada 14:01 para 94 km
    # de rota — 282 km/h. Nao ha caminhao assim, entao a viagem nao e essa.
    # T5 nao se aplica a PERNA VAZIA: a "saida" dela e a conclusao da carga A — um limite
    # herdado, nao um evento do veiculo. A carreta pode ter ficado parada dias antes de
    # partir, e ai a velocidade implicita nao descreve viagem nenhuma. A pergunta certa para
    # a perna e outra (P1, abaixo).
    if dsaida and nolocal and nolocal > dsaida and dist_plan and not vazia:
        _h = (nolocal - dsaida).total_seconds() / 3600.0
        if _h > 0:
            _v = float(dist_plan) / _h
            if _v > VEL_MAX_CRIVEL:
                add(num, 'T5', 'alta',
                    f'velocidade impossivel: {dist_plan:.0f} km em {_h:.1f} h = {_v:.0f} km/h '
                    f'— saida ou chegada esta errada')

    # ── DOCUMENTO
    if not tem_rota and not vazia:
        add(num, 'D1', 'baixa', 'sem rota planejada (linha do mapa nao desenha)')
    if robo and not vazia and not man:
        add(num, 'D2', 'media', 'carga do robo sem manifesto_origem (trava anti-duplicata cega)')
    if not vazia and dla is None:
        add(num, 'D3', 'alta', 'destino sem coordenada — nenhuma regra de chegada pode julgar')

    def _fim_de(placa):
        _t = regua.teto_veiculo(_por_veic, pl.mercosul(placa or ''), dcarg, cid)
        return min(fim, _t) if _t else fim

    # ── SENSOR
    p1 = pontos(c1, base, _fim_de(c1)) if c1 else []
    pc = pontos(cav, base, _fim_de(cav)) if cav else []
    p2 = pontos(c2, base, _fim_de(c2)) if c2 else []
    principal, papel = (p1, 'carreta1') if p1 else ((p2, 'carreta2') if p2 else (pc, 'cavalo'))
    # a CONTAGEM do S3 e a do emprestimo do cavalo no motor: janela inteira (EMBARQUES_JANELA_VEICULO
    # corta a evidencia, nao a contagem). Desligada, sao as mesmas listas.
    _n_princ = len(pontos(c1 if papel == 'carreta1' else (c2 if papel == 'carreta2' else cav), base, fim)) \
        if regua.JANELA_VEICULO else len(principal)
    _n_cav = len(pontos(cav, base, fim)) if (regua.JANELA_VEICULO and cav) else len(pc)
    if not principal:
        add(num, 'S1', 'alta', 'CEGA: nenhuma placa da carga transmitiu no periodo',
            f'cavalo={cav} carreta={c1}')
        continue
    if len(principal) > 1:
        gap = max((principal[i][0] - principal[i-1][0]).total_seconds()/3600
                  for i in range(1, len(principal)))
        if gap >= GAP_ALERTA_H:
            add(num, 'S2', 'baixa', f'buraco de sinal de {gap:.0f} h no rastreio ({papel})')
    if papel != 'cavalo' and pc and _n_cav > 3 * max(1, _n_princ):
        add(num, 'S3', 'baixa',
            f'cavalo tem {_n_cav} pontos contra {_n_princ} da carreta — sensor mais pobre em uso',
            f'{papel}={c1 or c2}')

    # CARRETA CONGELADA NA 3S (EMBARQUES_CARRETA_CONGELADA) — a regua do motor, no mesmo ponto: o trecho em que
    # a carreta repete posicao e odometro ENQUANTO a SM da GR diz que o cavalo engatado estava longe sai da serie,
    # e os pontos do cavalo entram (`fontes_gps.descongelar`). Sem isto o aferidor mediria pela repeticao o que o
    # motor provou pelo cavalo (C-2026-001472: QXG2651 congelada em Porto Ferreira desde 08/10, SM 212905 "Em
    # Cliente" em Anapolis). As contagens do S3 e do emprestimo do cavalo ficam na serie ORIGINAL, como no motor.
    # O CAVALO TAPA A CARRETA (EMBARQUES_CAVALO_TAPA, 15/10/26) — a regua do motor, no mesmo ponto.
    if papel != 'cavalo' and cav and pc and fontes_gps.cavalo_tapa_ligado():
        _desc, _tapa = fontes_gps.tapar_com_cavalo(cur, c1 if papel == 'carreta1' else c2, cav, principal, pc, dcarg,
                                                   dest=(float(dla), float(dln)) if dla is not None else None)
        if _tapa:
            principal = _desc
    elif papel != 'cavalo' and cav and pc and fontes_gps.congelada_ligado():
        _desc, _ntir, _npos = fontes_gps.descongelar(cur, c1 if papel == 'carreta1' else c2, cav,
                                                     principal, pc, dcarg)
        if _ntir:
            principal = _desc

    # As duas pontas da perna, para o lado da perna (mesma regua do motor, §20.6).
    _P_ORG = (float(ola), float(oln)) if ola is not None else None
    _P_DST = (float(dla), float(dln)) if dla is not None else None

    # A regua das paradas da GR (EMBARQUES_PARADAS_GR, 13/10/26) so vale onde o MOTOR a aplica: carga do robo,
    # nao cancelada, sem ligacao, perna vazia nao, sensor = o cavalo. Fora disso o aferidor julgaria por uma
    # saida que ninguem grava (C-2026-001436, reemitida como C-1444: V1 virava um C1 eterno).
    _gr_vale = (PARADAS_GR and papel == 'cavalo' and not vazia and robo and cont_em is None
                and status not in ('Cancelada', 'Continuada'))

    # SENSOR EMPRESTADO DO CAVALO (EMBARQUES_SENSOR_CAVALO, no ar desde 24/09) — a regua do motor: a carreta que
    # fala pouco empresta a saida e a chegada do cavalo que ESTEVE na origem, se ele tem mais de FATOR vezes os
    # pontos dela; o cavalo so preenche ou ANTECIPA (> 30 min). Ate 14/10/26 o aferidor nao tinha a regra e
    # media pela carreta o que o motor provou pelo cavalo: C-2026-001364 virava C2 (saida "sem lastro") e a
    # C-2026-001495 F2 ("fechou antes de chegar"). Rara enquanto so ~27% dos cavalos estavam na 3S; com a
    # Insignia lendo todo cavalo (escopo `todas`) passa a ser comum.
    _cav_vale, _saida_cav, _torg_cav = False, None, None
    if (SENSOR_CAVALO and papel != 'cavalo' and pc and _P_ORG is not None
            and _n_cav > SENSOR_CAVALO_FATOR * max(1, _n_princ)):
        _d0c = dists(pc, _P_ORG[0], _P_ORG[1], _P_DST)
        if _d0c and min(k for _, k, v in _d0c) <= RAIO_ORIGEM:
            _cav_vale = True
            _torg_cav = next(d for d, k, v in _d0c if k <= RAIO_ORIGEM)
            _saida_cav = next((d for d, k, v in _d0c if k > RAIO_ORIGEM and d > _torg_cav), None)

    # ── VINCULO com a origem
    piso = None            # instante a partir do qual uma chegada e crivel (mesma regra do motor)
    if ola is not None:
        d0 = dists(principal, float(ola), float(oln), _P_DST)
        if d0:
            mino = min(k for _, k, v in d0)
            # Tolerancia de metropole tambem na ORIGEM: o patio/CD fica fora do centroide,
            # entao parada longa por perto vale como presenca (mesmo criterio do destino).
            perto_o = [(d, k) for d, k, v in d0 if k <= RAIO_METRO]
            horas_o = ((perto_o[-1][0] - perto_o[0][0]).total_seconds()/3600
                       if len(perto_o) > 1 else 0.0)
            esteve = mino <= RAIO_ORIGEM or (mino <= RAIO_METRO and horas_o >= PARADA_MIN_H)
            # SAIDA PELA PARADA DA GR (EMBARQUES_PARADAS_GR, 13/10/26) — a regua do motor
            # (fontes_gps.saida_pela_parada): a coleta comecou com o cavalo ja fora da origem, e a GR diz
            # quando ele deixou a cidade. Nao e "nunca esteve na origem" (V1): e presenca provada por outra
            # fonte, e a saida vira o piso da chegada, como no motor.
            _saida_gr = None
            if (not esteve and _gr_vale and d0[0][1] > RAIO_ORIGEM and fontes_gps.paradas_valem(cur, cav)):
                _saida_gr = fontes_gps.saida_pela_parada(
                    cur, cav, ocid, ouf, dcarg, principal[0][0],
                    ate=regua.teto_veiculo(_por_veic, pl.mercosul(cav or ''), dcarg, cid))
            if _saida_gr:
                piso = _saida_gr
                if not dsaida:
                    add(num, 'C1', 'media', f'saiu da origem em {str(_saida_gr)[:16]} (parada da GR) '
                                            f'e a saida NAO foi gravada')
            elif not esteve:
                # o cavalo esteve la? entao a carreta do documento e que esta errada
                dc = dists(pc, float(ola), float(oln), _P_DST) if pc else []
                quem = ('so o CAVALO esteve na origem — carreta errada no documento'
                        if dc and min(k for _, k, v in dc) <= RAIO_ORIGEM
                        else 'nem carreta nem cavalo estiveram na origem')
                # a distancia CRUA na mensagem: com o lado da perna o minimo pode ser LONGE
                _mino_cru = min(k for _, k, v in dists(principal, float(ola), float(oln)))
                add(num, 'V1', 'alta',
                    f'a placa rastreada NUNCA esteve na origem ({_mino_cru:.0f} km no minimo) — {quem}',
                    f'origem={ocid}')
                # o motor tira a saida do cavalo (sensor emprestado): o piso da chegada e o mesmo
                if _cav_vale:
                    piso = _saida_cav or _torg_cav
            else:
                # PRIMEIRA presenca na origem, nao a de menor distancia: numa viagem que
                # volta para a base (A->B->A) o ponto mais proximo da origem e a VOLTA, e
                # ancorar ali joga a chegada em B para antes do piso, descartando-a.
                # (Mesma armadilha que o `indice_saida_origem` do geocoding ja documenta.)
                t_org = next((d for d, k, v in d0 if k <= RAIO_ORIGEM), None) or \
                        next(d for d, k, v in d0 if k == mino)
                saiu = next((d for d, k, v in d0 if k > RAIO_ORIGEM and d > t_org), None)
                # sensor emprestado: a saida do cavalo preenche ou antecipa a da carreta (regua do motor)
                if _cav_vale and _saida_cav is not None and (saiu is None or _saida_cav < saiu - timedelta(minutes=30)):
                    saiu = _saida_cav
                piso = saiu or t_org
                # ── CICLO: saida
                if saiu and not dsaida:
                    add(num, 'C1', 'media', f'saiu da origem em {str(saiu)[:16]} e a saida NAO foi gravada')
                if dsaida and not saiu:
                    # Saida DIGITADA por pessoa nao e defeito do motor — e lancamento manual
                    # sem lastro de GPS. Separado, porque a acao e outra (falar com quem lancou).
                    if saida_auto:
                        add(num, 'C2', 'alta',
                            'saida AUTOMATICA gravada mas o GPS nao mostra a carreta deixando a origem')
                    else:
                        add(num, 'C5', 'baixa',
                            'saida digitada a mao, sem lastro no GPS (nao e defeito do motor)')
                # ── C7: a saida gravada tem uma PARADA na origem por tras?
                #
                # Quem carrega, para. O `perto_com_parada` da SAIDA nao exige parada (so o
                # da chegada passou a exigir em 09/09/26), entao passar perto da origem em
                # rodovia conta como "esteve la" e a saida sai fabricada do momento em que a
                # placa cruza para fora do raio.
                #
                # O caso: a C-2026-000648 (Canapolis -> Juiz de Fora) ganhou saida em
                # 05/09 02:25 porque a carreta passou a 6,6 km de Canapolis a 74 km/h —
                # a caminho de OUTRA carga dela (a C-2026-000656, Hidrolandia -> Duque de
                # Caxias). A viagem que o mapa desenhava nunca aconteceu com essa carreta.
                #
                # E ACHADO, nao conserto: mudar a regra da saida seria prospectivo (o motor
                # grava saida so quando o campo esta vazio e nunca apaga), custaria o piso da
                # chegada dessas cargas, e vale para 2 casos. Aqui o custo e uma linha e o
                # risco e zero.
                if dsaida and saida_auto and any(k <= RAIO_ORIGEM for _, k, _ in d0)                         and not any(parado(v) for _, k, v in d0 if k <= RAIO_ORIGEM):
                    _mk = min(k for _, k, _ in d0 if k <= RAIO_ORIGEM)
                    add(num, 'C7', 'alta',
                        f'SAIDA FABRICADA: a placa passou a {_mk:.1f} km da origem mas NUNCA '
                        f'PAROU la — quem carrega, para. A viagem desenhada pode ser de outra carga',
                        f'saida gravada={str(dsaida)[:16]} · origem={ocid}')

                if not saiu and ativo and idade_d >= PARADA_ABERTA_D:
                    add(num, 'C4', 'media',
                        f'carga ativa ha {idade_d} dias e a placa nunca saiu da origem')

    if dla is None:
        continue
    dd = dists(principal, float(dla), float(dln), _P_ORG)
    if not dd:
        continue
    # Mesma regra do motor: chegada so conta DEPOIS de ter saido (ou de ter estado na
    # origem). Sem esse piso, o auditor acusa chegada em ponto anterior a partida — foi
    # o que gerou 18 falsos C3 quando o robo passou a exigir a ordem.
    # TETO, simetrico do piso: a viagem nao pode ter chegada depois de a carreta ja ter
    # comecado outra. Mesma regra do motor — reguas diferentes geram achado fantasma.
    teto = None
    if c1:
        _seg = [dt for dt, nm in prox_carreta.get(pl.mercosul(c1), []) if dt > dcarg]
        if _seg:
            teto = datetime.combine(min(_seg), _time()) + timedelta(days=1)
    dd_validos = [(d, k, v) for d, k, v in dd
                  if (piso is None or d >= piso) and (teto is None or d <= teto)]
    cheg, como = chegada(dd_validos) if dd_validos else (None, None)
    # carreta dormida em cima da chegada: o instante e o do cavalo (mesma regua do motor)
    if papel != 'cavalo' and pc:
        # o piso da carreta dormida e o proprio ponto em que ela acorda (11/09 no patio, na
        # C-632) — para o cavalo vale a saida GRAVADA, como no motor (max(saida gps, gravada))
        piso_c = min(piso, dsaida) if (piso and dsaida) else (dsaida or piso)
        dd_cav = [(d, k, v) for d, k, v in dists(pc, float(dla), float(dln), _P_ORG)
                  if (piso_c is None or d >= piso_c) and (teto is None or d <= teto)]
        cheg, como = regua.chegada_emprestada(cheg, como, dd, dd_cav)
    # sensor emprestado: a chegada do cavalo (parado no raio) antecipa a da carreta — o piso do motor e
    # max(saida apurada, saida gravada)
    if _cav_vale:
        _piso_cv = max(x for x in (piso, dsaida) if x) if (piso or dsaida) else None
        _dcv = [(d, k, v) for d, k, v in dists(pc, float(dla), float(dln), _P_ORG)
                if (_piso_cv is None or d >= _piso_cv) and (teto is None or d <= teto)]
        _cc, _comocc = perto_com_parada(_dcv, RAIO_CHEGADA, RAIO_METRO, exigir_parada=True) if _dcv else (None, None)
        if _cc is not None and (cheg is None or _cc < cheg - timedelta(minutes=30)):
            cheg, como = _cc, (_comocc or 'estrita') + '+cavalo'
    # CHEGADA PELA PARADA DA GR (EMBARQUES_PARADAS_GR, 13/10/26) — a regua do motor: a chegada do GPS e o
    # 1o ponto coletado (a coleta comecou no destino), e a 1a parada da GR na cidade de destino e a chegada.
    if (_gr_vale and cheg is not None
            and cheg <= principal[0][0] + timedelta(minutes=1) and fontes_gps.paradas_valem(cur, cav)):
        _c_gr = fontes_gps.chegada_pela_parada(cur, cav, dcid, duf, dcarg, piso, cheg,
                                               dist_km=dist_plan, vel_max=VEL_MAX_CRIVEL)
        if _c_gr and _c_gr < cheg:
            cheg, como = _c_gr, 'parada_gr'
    mind = min(k for _, k, v in dd)

    # ── CICLO: chegada
    if cheg and not nolocal:
        add(num, 'C3', 'media', f'chegou ao destino em {str(cheg)[:16]} e a chegada NAO foi gravada',
            f'{como} · destino={dcid}')

    # ── C6: a chegada GRAVADA tem o veiculo PARADO?
    #
    # Esta invariante custa uma linha e teria acendido 240 de 292 luzes na primeira rodada
    # do aferidor, em 08/09 — o defeito do anel (secao 21.1) passou por duas auditorias
    # completas sem ser visto porque ninguem perguntou a velocidade no instante marcado.
    # A secao 4.3 sempre disse "carreta entra no destino E PARA"; o codigo tinha perdido o
    # "e para", e o instante gravado era a borda do raio, com o caminhao a 60 km/h.
    #
    # Tolerancia de amostragem: procura o ponto mais proximo do instante gravado dentro de
    # 10 min. Sem isso, chegada gravada entre dois pings viraria falso positivo.
    if nolocal and dd:
        _perto = min(dd, key=lambda x: abs((x[0] - nolocal).total_seconds()))
        if abs((_perto[0] - nolocal).total_seconds()) <= 600:
            _d, _k, _v = _perto
            # So acusa se havia ALTERNATIVA. Quando o aparelho entra no raio rodando e cala
            # antes de reportar repouso (a carreta dorme ao encostar — secao 20.4), o unico
            # instante disponivel E um ponto em movimento, e a regua chama isso de
            # 'presumida_silencio' de proposito. Acusar ai seria cobrar do motor uma prova
            # que o aparelho nao deu.
            _havia_parado = any(parado(v) for d, k, v in dd_validos if k <= RAIO_CHEGADA)
            if not parado(_v) and _havia_parado:
                add(num, 'C6', 'media',
                    f'chegada gravada com o veiculo EM MOVIMENTO ({_v:.0f} km/h) a '
                    f'{_k:.1f} km do destino, havendo ponto PARADO disponivel — '
                    f'instante de borda de raio, nao de chegada',
                    f'gravada={str(nolocal)[:16]} · ponto={str(_d)[:16]}')

    # ── P1: a PERNA descreve deslocamento?
    #
    # A perna vazia so existe se a carreta saiu de um lugar e foi para outro. Quando ela JA
    # ESTAVA no destino no inicio da janela, nao ha reposicionamento: ha uma carreta parada
    # esperando a proxima carga, e a "perna" e efeito cascata de um fechamento errado da
    # carga anterior (secao 16.3). A secao 17.4 tinha achado 9 casos assim olhando mapa a
    # mapa; aqui e uma linha.
    #
    # A chegada < 1 h so e "sem deslocamento" se a carreta NAO estava do lado da ORIGEM perto da abertura (14/10/26).
    # Entre cidades VIZINHAS a perna real e curta: sair do raio de 30 km de Guarulhos e entrar no de 20 km de Jundiai
    # leva 5 min (V-2026-000384), Rio -> Seropedica 15 min; a V-2026-000266 estava do lado da origem ate a abertura e
    # chegou 36 min depois — deslocou. O caso de verdade e o da conclusao documental atrasada: a V-2026-000186 abre a
    # 00:00 com a carreta ja a 3,5 km do destino e nenhum ponto do lado da origem. Janela de prova: 3 h antes a 1 h
    # depois da abertura, com o lado da perna (`dists` com a outra ponta), a mesma regua do motor.
    _sem_deslocamento = False
    # Perna sem a coordenada da origem (rota ainda nao tracada) nao se julga: sem a ponta nao ha lado da origem.
    if vazia and cheg and dsaida and ola is not None and (cheg - dsaida).total_seconds() / 3600.0 < 1.0:
        _do = dists(principal, float(ola), float(oln), _P_DST)
        _sem_deslocamento = not any(dsaida - timedelta(hours=3) <= d <= dsaida + timedelta(hours=1)
                                    and k <= RAIO_ORIGEM for d, k, v in _do)
    if _sem_deslocamento:
        add(num, 'P1', 'media',
            f'PERNA SEM DESLOCAMENTO: a carreta ja estava no destino quando a janela abriu '
            f'({str(dsaida)[:16]}) — nao ha reposicionamento a medir',
            f'destino={dcid} · rota={float(dist_plan or 0):.0f} km')

    # ── FECHAMENTO
    if (status in ('Entregue', 'Cancelada', 'Continuada') or cont_em is not None) and dconc:
        conc = dconc if isinstance(dconc, datetime) else datetime.combine(dconc, _time())
        if not cheg:
            # fechou sem nenhuma prova de chegada
            so_cavalo = False
            depois = [n for dt_, n in prox_cavalo.get(pl.mercosul(cav), []) if dt_ > dcarg]
            depois_car = [n for dt_, n in prox_carreta.get(pl.mercosul(c1 or ''), []) if dt_ > dcarg]
            if depois and not depois_car:
                so_cavalo = True
            if so_cavalo:
                add(num, 'F5', 'alta',
                    f'ENTREGUE mas a carreta nunca chegou ({mind:.0f} km) e so o CAVALO pegou carga nova '
                    f'— e desengate, nao entrega', f'proxima do cavalo={depois[0]}')
            else:
                # ENCERRAMENTO e ENTREGA sao eventos diferentes (secao 4.2), e ate 09/09/26
                # o F1 misturava os dois num balde so. Manifesto novo da MESMA carreta prova
                # que a VIAGEM acabou — uma carreta carregada nao fica em dois lugares — mas
                # nao prova entrega nenhuma. Sao 38 das 39 cargas do F1 antigo: elas nao
                # deixam de ser entregas nao provadas, mas deixam de ser encerramentos
                # inexplicados, que e outra coisa e leva a outra acao.
                _doc = [n for dt_, n in prox_carreta.get(pl.mercosul(c1 or ''), []) if dt_ > dcarg]
                # SM da Insignia encerrada no destino com a placa muda (06/10/26): o FIM DE
                # VIAGEM é o motorista encerrando a viagem lá — lastro documental, como o
                # manifesto novo, e também não é entrega provada.
                if motivo == 'sm_encerrada':
                    add(num, 'F1d', 'media',
                        f'ENTREGA NAO PROVADA (encerramento tem lastro): a GR encerrou a SM '
                        f'no destino e a placa ficou muda; aproximacao maxima do GPS {mind:.0f} km',
                        f'motivo=sm_encerrada · destino={dcid}')
                elif _doc:
                    add(num, 'F1d', 'media',
                        f'ENTREGA NAO PROVADA (encerramento tem lastro): aproximacao maxima '
                        f'do destino {mind:.0f} km, mas a carreta saiu em manifesto novo',
                        f'motivo={motivo or "(perdido no import)"} · destino={dcid} · '
                        f'proxima={_doc[0]}')
                else:
                    add(num, 'F1', 'alta',
                        f'FECHADA SEM PROVA NENHUMA: aproximacao maxima do destino '
                        f'{mind:.0f} km e a carreta nao saiu em manifesto novo',
                        f'motivo={motivo or "(perdido no import)"} · destino={dcid}')
        else:
            atraso = (cheg - conc).total_seconds() / 3600
            if atraso > TOL_H:
                add(num, 'F2', 'alta',
                    f'FECHADA CEDO: fechou {str(conc)[:16]} e so chegou {str(cheg)[:16]} '
                    f'({atraso/24:.1f} dias depois)')
            else:
                # A conclusao legitima e um destes dois instantes: a SAIDA do destino, ou
                # chegada + DWELL_H. Nao ha teto fixo — um caminhao pode ficar tres dias na
                # fila de descarga e sair no terceiro, e fechar ali esta certo. (A 1a versao
                # desta regra usava teto de 36 h e acusava 69 cargas corretas.)
                depois = [(d, k) for d, k, v in dd if d > cheg]
                if regua.SAIDA_DESTINO_COERENTE:
                    # a MESMA regua do motor (embarques_regua.saida_do_destino, 13/10/26): chegada que o
                    # motor provou pelo CAVALO tem a saida medida no cavalo; raio relativo a parada; so
                    # sai quem esteve. Com o raio fixo daqui o F3 acusava a conclusao certa do motor.
                    if nolocal_fonte and '+cavalo' in nolocal_fonte and pc:
                        _dcv = [(d, k) for d, k, v in dists(pc, float(dla), float(dln), _P_ORG)
                                if d > cheg and (teto is None or d <= teto)]
                        if _dcv:
                            depois = _dcv
                    _kc = min((k for d, k, v in dd if d >= cheg), default=None)
                    saiu_dst, _, _ = regua.saida_do_destino(depois, _kc)
                else:
                    saiu_dst = next((d for d, k in depois if k > RAIO_ORIGEM), None)
                esperados = [x for x in (saiu_dst, cheg + timedelta(hours=DWELL_H)) if x]
                # CONCLUSÃO PELO CLIENTE (EMBARQUES_ANCORA_FECHA, 16/10/26) — a régua do motor: com o cliente provado, a
                # saída do cliente (sem voltar em 6 h) ou 24 h nele também é instante com lastro. Os campos do cliente são
                # os que o motor gravou; a série é a mesma que este aferidor usa (`principal`).
                if _anc.fecha_ligado():
                    cur.execute("SELECT cliente_chegada_em, cliente_saida_em, ancora_lat, ancora_lng FROM embarques_cargas "
                                "WHERE id = %s", (cid,))
                    _r = cur.fetchone()
                    if _r and _r[0] and _r[2] is not None:
                        _pl_sens = c1 if papel == 'carreta1' else (c2 if papel == 'carreta2' else cav)
                        _cc, _ = _anc.conclusao_pelo_cliente({'cliente_chegada_em': _r[0], 'cliente_saida_em': _r[1]},
                                                             {'lat': float(_r[2]), 'lng': float(_r[3])}, principal,
                                                             fim_janela=_fim_de(_pl_sens), agora=HOJE)
                        if _cc:
                            esperados.append(_cc)
                erro = min(abs((conc - e).total_seconds()/3600) for e in esperados)
                if erro > TOL_H:
                    ref = 'saida do destino' if saiu_dst and abs((conc-saiu_dst).total_seconds()/3600) == erro \
                          else f'chegada+{DWELL_H:.0f}h'
                    # ...menos na PERNA VAZIA, onde a conclusao E a saida da carga B por
                    # definicao. A carreta chega ao ponto de recarga e ESPERA — a V-2026-000017
                    # esperou 23 dias — e isso nao e recorte errado, e o significado do campo.
                    # Medir perna com regua de carga fabricou 7 achados de uma vez em 09/09/26.
                    # ...nem na SM da Insignia encerrada com a placa muda (06/10/26): ali a conclusao
                    # e o FIM DE VIAGEM declarado, porque o ponto 24 h depois nunca vem — mesma
                    # regua do motor (`fontes_gps.encerramento_sm`), senao as duas brigam (§20.6).
                    # ...nem no terceiro mudo no destino (30/11/26): a conclusao e o ultimo ponto visto la.
                    if not vazia and motivo not in ('sm_encerrada', 'terceiro_mudo_no_destino'):
                        add(num, 'F3', 'media',
                            f'RECORTE ERRADO: fechou {str(conc)[:16]}, {erro:.0f} h longe do '
                            f'instante com lastro ({ref})', f'chegada={str(cheg)[:16]}')
    elif ativo and cheg:
        # A permanencia se mede contra a ULTIMA OBSERVACAO, nao contra o relogio de parede.
        # O motor so fecha por DWELL_H quando existem DWELL_H de serie depois da chegada —
        # ele nao pode afirmar permanencia que ninguem viu. Medindo contra HOJE, o aferidor
        # acusava 7 cargas de 06-08/09 que o motor deixou abertas com toda a razao: a base
        # local termina em 08/09 18:32 e o resto do "tempo decorrido" nao tem dado nenhum.
        # E a mesma armadilha da secao 16.1 (frescor medido contra utcnow) e a mesma regra
        # da secao 21.10: regua do aferidor tem de ser a regua do motor.
        # "Aberta ha tempo demais" e outra pergunta, e ja tem codigo proprio: F6.
        h = (dd[-1][0] - cheg).total_seconds() / 3600
        if h > DWELL_H:
            add(num, 'F4', 'media',
                f'NAO FECHOU: chegou {str(cheg)[:16]}, ja observadas {h/24:.1f} dias de '
                f'permanencia e segue "{status}"', como)
    if ativo and idade_d > HORIZONTE_D:
        add(num, 'F6', 'media', f'aberta ha {idade_d} dias — passou do horizonte de {HORIZONTE_D}')

# ── L1: a ORDEM DE COLETA discorda do manifesto (carreta/cavalo/motorista). Registro feito pelo
# passo de coleta (embarques_coleta); aqui so vira luz. Quem decide qual placa rodou e o GPS —
# e a decisao ainda nao esta automatizada (15/09/26).
cur.execute("SELECT 1 FROM information_schema.columns WHERE table_name='embarques_cargas' AND column_name='coleta_conferencia'")
if cur.fetchone():
    cur.execute("SELECT numero, coleta_origem, coleta_conferencia FROM embarques_cargas WHERE coleta_conferencia IS NOT NULL AND id = ANY(%s)",
                ([r[0] for r in CARGAS],))
    for num, col, conf in cur.fetchall():
        add(num, 'L1', 'media', f'ORDEM DE COLETA {col} discorda do manifesto: {conf}')

# ── L2: PERNA VAZIA POR CIMA DE UMA CARGA SEM CHEGADA do mesmo cavalo, com outra carreta. Se
# a perna da carreta Y (puxada de fato por este cavalo: a carga A dela e deste cavalo e termina
# onde a perna comeca) cobre a janela da carga com carreta X que nunca chegou, a carga esta com
# a carreta errada no documento e o gerador fabricou uma perna em cima da viagem carregada
# (C-662 / V-130, 17/09/26: manifesto dizia HMV3G86 (em Goias), a viagem foi com a QXF1I45).
# A 1a versao usava so o cavalo carimbado na perna (o de B) e acusava 44 — quase tudo perna de
# outro cavalo ou LACUNA de 9 dias cobrindo cargas provadas.
# placa comparada pela CHAVE (pl.sql_chave): a carga guarda a grafia do SSW e a perna/carga
# antiga pode ter a outra grafia do mesmo veículo (03/10/2026)
_k = pl.sql_chave
cur.execute(f"""
    SELECT c.numero, c.carreta1_placa, v.numero, v.carreta1_placa
      FROM embarques_cargas c
      JOIN embarques_cargas v ON v.viagem_vazia AND COALESCE(v.criada_por_robo, FALSE)
       AND {_k('v.cavalo_placa')} = {_k('c.cavalo_placa')} AND {_k('v.carreta1_placa')} <> {_k('c.carreta1_placa')}
       AND v.data_saida_real IS NOT NULL AND v.data_conclusao IS NOT NULL
      JOIN embarques_cargas a ON {_k('a.carreta1_placa')} = {_k('v.carreta1_placa')} AND COALESCE(a.viagem_vazia, FALSE) = FALSE
       AND {_k('a.cavalo_placa')} = {_k('v.cavalo_placa')} AND a.data_conclusao = v.data_saida_real
     WHERE c.id = ANY(%s) AND COALESCE(c.viagem_vazia, FALSE) = FALSE AND c.carreta1_placa IS NOT NULL
       AND c.no_local_desde IS NULL
       AND COALESCE(c.data_saida_real, c.data_carregamento::timestamp) < v.data_conclusao
       AND COALESCE(c.data_conclusao, NOW()) > v.data_saida_real
       AND LEAST(COALESCE(c.data_conclusao, NOW()), v.data_conclusao)
         - GREATEST(COALESCE(c.data_saida_real, c.data_carregamento::timestamp), v.data_saida_real) >= interval '12 hours'
""", ([r[0] for r in CARGAS],))
for num, car_c, vnum, car_v in cur.fetchall():
    add(num, 'L2', 'alta', f'sem chegada, e a perna {vnum} (carreta {car_v}) puxada por este cavalo cobre a '
        f'janela desta carga (carreta {car_c} no documento) — carreta errada no manifesto: a perna e a viagem carregada')

# ── R1: STATUS QUE REGREDIU POR ROBO. Le o log, nao o estado: o estado de hoje pode estar
# certo e a carga ter ido e voltado no meio (C-864 oscilou 3 dias entre Desengatada e No
# destino sem nenhuma invariante de estado acusar). Regressao = robo escrevendo um status
# de ordem menor do que o anterior. O worker nao loga (§21.13), entao so pega diario e
# atemporal — que sao exatamente os dois que brigam.
ORDEM_STATUS = {'Aberta': 0, 'Em rota': 1, 'No destino': 2, 'Desengatada': 3, 'Continuada': 3,
                'Entregue': 4, 'Cancelada': 4}
def _st(v):
    return str(v or '').split(' (')[0].strip()
cur.execute("""SELECT c.numero, l.usuario_nome, l.valor_anterior, l.valor_novo, l.editado_em
                 FROM embarques_cargas_log l JOIN embarques_cargas c ON c.id = l.carga_id
                WHERE l.campo = 'status' AND c.id = ANY(%s)
                  AND (l.usuario_nome ILIKE 'rob%%')
                ORDER BY l.editado_em""", ([r[0] for r in CARGAS],))
_regr = Counter()
for num, quem, de, para, quando in cur.fetchall():
    a, b = ORDEM_STATUS.get(_st(de)), ORDEM_STATUS.get(_st(para))
    if 'manifesto voltou' in str(para or ''):     # retratacao deliberada da reconciliacao, nao briga
        continue
    if 'reemissão tardia' in str(para or ''):     # a carga A volta a ser a viagem (EMBARQUES_REEMISSAO_TARDIA)
        continue
    if a is not None and b is not None and b < a:
        _regr[num] += 1
        if _regr[num] == 1:
            add(num, 'R1', 'alta', f'STATUS REGREDIU por robo: {_st(de)} -> {_st(para)} '
                f'({quem}, {str(quando)[:16]}) — dois escritores brigando pelo mesmo campo', '')
for num, n in _regr.items():
    if n > 1:
        for a_ in achados:
            if a_['carga'] == num and a_['codigo'] == 'R1':
                a_['achado'] += f' · {n}x no periodo'

# ── relatorio
por_cod = Counter(a['codigo'] for a in achados)
por_grav = Counter(a['gravidade'] for a in achados)
cargas_com = len({a['carga'] for a in achados})
NOMES = {
    'S1': 'CEGA — nenhuma placa transmitiu', 'S2': 'buraco de sinal >= 24 h',
    'S3': 'cavalo mede melhor que a carreta em uso',
    'V1': 'placa rastreada nunca esteve na origem',
    'C1': 'saiu e a saida nao foi gravada', 'C2': 'saida gravada sem lastro no GPS',
    'C3': 'chegou e a chegada nao foi gravada', 'C4': 'ativa ha dias sem sair da origem',
    'F1': 'FECHADA SEM PROVA NENHUMA (nem GPS nem manifesto novo)',
    'F1d': 'entrega nao provada, mas encerramento tem lastro documental', 'F2': 'FECHADA CEDO (chegou depois)',
    'F3': 'recorte da conclusao errado', 'F4': 'chegou e nao fechou',
    'F5': 'entrega que era DESENGATE', 'F6': 'aberta alem do horizonte',
    'T5': 'velocidade implicita impossivel', 'T1': 'chegada anterior a saida', 'T2': 'conclusao anterior a chegada',
    'T3': 'conclusao anterior a saida (zera o km na tela)', 'T4': 'conclusao anterior ao carregamento',
    'C5': 'saida digitada a mao, sem lastro',
    'C6': 'chegada gravada com o veiculo EM MOVIMENTO (borda de raio)',
    'C7': 'saida fabricada — a placa passou pela origem sem parar',
    'R1': 'STATUS REGREDIU por robo (log)', 'L2': 'perna vazia por cima de carga do mesmo cavalo (carreta errada no documento?)', 'L1': 'ordem de coleta discorda do manifesto (placa/motorista)',
    'P1': 'perna vazia sem deslocamento (a carreta ja estava la)', 'D1': 'sem rota planejada', 'D2': 'sem manifesto_origem', 'D3': 'destino sem coordenada',
}
print(f'AUDITORIA GERAL — {len(CARGAS)} cargas entre {A.desde} e {A.ate}')
print(f'{cargas_com} cargas com pelo menos um achado ({cargas_com/max(1,len(CARGAS))*100:.0f}%) · '
      f'{len(achados)} achados no total')
print(f'gravidade: ' + ' · '.join(f'{g}={n}' for g, n in por_grav.most_common()))
print(f'\n{"cod":<5} {"n":>5}  {"grav":<6} descricao')
ordem = {'alta': 0, 'media': 1, 'baixa': 2}
grav_de = {a['codigo']: a['gravidade'] for a in achados}
for cod, n in sorted(por_cod.items(), key=lambda x: (ordem[grav_de[x[0]]], -x[1])):
    print(f'{cod:<5} {n:>5}  {grav_de[cod]:<6} {NOMES.get(cod, "")}')

print('\nOS 30 ACHADOS DE GRAVIDADE ALTA:')
altos = [a for a in achados if a['gravidade'] == 'alta']
for a in altos[:30]:
    print(f'   {a["carga"]:<15} {a["codigo"]:<4} {a["achado"]}')
if len(altos) > 30:
    print(f'   ... e mais {len(altos)-30}')

with open(A.csv, 'w', newline='', encoding='utf-8-sig') as f:
    w = csv.DictWriter(f, ['carga', 'codigo', 'gravidade', 'achado', 'prova'], delimiter=';')
    w.writeheader(); w.writerows(achados)
print(f'\n-> {A.csv} ({len(achados)} linhas)')
cn.close()
