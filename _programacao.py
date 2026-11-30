# -*- coding: utf-8 -*-
"""Programação — a ORDEM DE COLETA (SSW 157) como registro próprio, fora do painel de cargas.

Decisão do Gabriel (15/09/26): a coleta não entra no painel de cargas (viraria lixo), mas o dado
tem de ser preservado para medir programado × realizado × tempo × tipo × embarcador. Então cada
ordem vira uma linha em `embarques_programacao`, alimentada pela fita a cada refresh do BI, com os
instantes que o SSW sobrescreve.

O ESTADO é DERIVADO, não o do SSW: a `situacao` do 157 não fecha sozinha — só a filial de Uberlândia
marca COLETADA (andre/stenio), a CAR nunca marca; em 15/09 havia 89 ordens COMANDADAS com limite
vencido, inclusive uma que já era manifesto do dia anterior. O que fecha uma ordem é o documento:

    cancelada              cancelada_em preenchido
    carga (C-xxx)          existe carga do robô para o manifesto desta ordem
    documento emitido      ctrc_gerado preenchido, OU um manifesto ligado a ela pela régua única
                           (`manifestos_sem_ordem.ligar`: pelo CTe ou pela placa, uma ordem por
                           manifesto). Até 07/10/26 só o CTe contava, e a ordem de Terceiro ligada
                           pela placa ficava "vencida sem documento" para sempre
    aguardando manifesto   COMANDADA com veículo, limite ainda não venceu
    vencida sem documento  COMANDADA/CADASTRADA, limite venceu, nada emitido
    sem veículo            CADASTRADA / PRE-CADAST (ainda sem conjunto)

Nada aqui é lido por régua nenhuma do app (raio, rota, KPI, status de carga).
"""
import re
import unicodedata
from datetime import date, datetime, timedelta

# FUSO (06/10/26): os carimbos do 157 (limite, cadastrada, comandada, coletada, cancelada,
# situacao_em) são HORA DE BRASÍLIA sem fuso — as ordens nascem das 7 às 18 h, com o vale do
# almoço, e o BI confere ao minuto com o SSW (NOD-000136: limite 10:00 no SSW e no BI). O
# container roda em UTC, então comparar com `datetime.now()` vencia a ordem 3 h antes do
# limite. `primeira_vez`/`ultima_vez`/`sumiu_em` são NOW() do Postgres, que é UTC.
BRT = timedelta(hours=3)


def sql_com_usuario(p=''):
    """ORDEM GERADA PELO SSW SEM NINGUÉM (30/11/26, Gabriel: "é lixo que não limparam"). A programação
    automática do SSW abre ordem sozinha (solicitante SISTEMA-PROGRAMADA, Serra → Brasília todo dia) sem
    quem cadastrou nem quem comandou; ninguém atende e ela vence — no lab de 27/10 eram 38, 37 vencidas e
    nenhuma virou carga. Fica fora das telas (Torre e aba Ordens) enquanto ninguém a assumir: se alguém
    comandar, ou ela ganhar CTRC/manifesto/carga, volta sozinha. A tabela segue guardando todas (§27.11)."""
    p = f'{p}.' if p else ''
    return (f"(NULLIF(TRIM({p}embarcador), '') IS NOT NULL OR {p}carga_id IS NOT NULL "
            f"OR {p}ctrc_gerado IS NOT NULL OR {p}manifesto IS NOT NULL)")


def agora_brt():
    """O instante atual no relógio do SSW (Brasília, sem fuso) — independe do TZ da máquina."""
    return datetime.utcnow() - BRT


DDL = """
CREATE TABLE IF NOT EXISTS embarques_programacao (
    coleta_origem   VARCHAR(20) PRIMARY KEY,      -- unidade-numero
    unidade         VARCHAR(5), numero VARCHAR(10), tipo VARCHAR(20),
    situacao_ssw    VARCHAR(20), situacao_em TIMESTAMP, limite_em TIMESTAMP,
    cadastrada_em   TIMESTAMP, cadastrada_por VARCHAR(40),
    comandada_em    TIMESTAMP, comandada_por VARCHAR(40),
    coletada_em     TIMESTAMP, coletada_por VARCHAR(40),
    cancelada_em    TIMESTAMP, cancelada_por VARCHAR(40),
    solicitante     VARCHAR(60), motorista VARCHAR(80),
    cavalo          VARCHAR(8), carreta VARCHAR(8),
    reme_cnpj       VARCHAR(14), reme_nome VARCHAR(160), reme_endereco VARCHAR(200), reme_cep VARCHAR(9), reme_cidade VARCHAR(80),
    dest_cnpj       VARCHAR(14), dest_nome VARCHAR(160), dest_cidade VARCHAR(80), dest_uf VARCHAR(2),
    ctrc_gerado     VARCHAR(20), manifesto VARCHAR(20),
    carga_id        INTEGER, carga_numero VARCHAR(20), carga_status VARCHAR(20), carga_via VARCHAR(10),
    embarcador      VARCHAR(40),
    estado          VARCHAR(24),
    primeira_vez    TIMESTAMP NOT NULL DEFAULT NOW(),
    ultima_vez      TIMESTAMP NOT NULL DEFAULT NOW(),
    sumiu_em        TIMESTAMP
);
ALTER TABLE embarques_programacao ADD COLUMN IF NOT EXISTS carga_via VARCHAR(10);
-- Frota / Agregado / Terceiro (21/09/26): a ordem de terceiro fica em "documento emitido" para
-- sempre, porque o robô só lança Frota e Agregado — e sem essa coluna a tela não dizia por quê.
ALTER TABLE embarques_programacao ADD COLUMN IF NOT EXISTS tipo_frota VARCHAR(10);
-- Agendamento (29/09/26): o gerente alinhou com os embarcadores escrever a data na observação da
-- ordem ("AGENDA 02/10"). `agendamento` é a data lida dali; `obs` guarda o texto para conferência.
ALTER TABLE embarques_programacao ADD COLUMN IF NOT EXISTS agendamento DATE;
ALTER TABLE embarques_programacao ADD COLUMN IF NOT EXISTS obs VARCHAR(300);
-- Régua única (07/10/26): por onde o manifesto foi ligado ('cte'|'placa') e, na ordem que ficou
-- sem manifesto, a ordem do mesmo cavalo que o levou (provável ordem em duplicidade).
ALTER TABLE embarques_programacao ADD COLUMN IF NOT EXISTS manifesto_via VARCHAR(10);
ALTER TABLE embarques_programacao ADD COLUMN IF NOT EXISTS duplicada_de VARCHAR(20);
CREATE INDEX IF NOT EXISTS ix_prog_limite ON embarques_programacao (limite_em);
CREATE INDEX IF NOT EXISTS ix_prog_estado ON embarques_programacao (estado);
"""


def _dt(v):
    try:
        return datetime.fromisoformat(str(v)[:19]) if v else None
    except (TypeError, ValueError):
        return None


def _s(v, n):
    v = str(v or '').strip()
    return v[:n] or None


# "AGENDA 02/10", "AGENDA02/10", "AGENDA DIA 05/10", "AGENDADO P/ 05/10/2026" — a palavra é
# obrigatória: a observação também carrega outras datas (NF, coleta), e só a que vem depois de
# AGEND* é o agendamento. Formatos medidos nas 33 ordens de 28–29/09/26 (17 com agenda).
_RE_AGENDA = re.compile(r'AGEND[A-Z]*([^|]{0,30})')      # [A-Z], não \w: "AGENDA02/10" (sem espaço)
_RE_DATA = re.compile(r'(?<!\d)(\d{1,2})\s*[/.-]\s*(\d{1,2})(?:\s*[/.-]\s*(\d{2,4}))?(?!\d)')


def ler_agendamento(obs, ref):
    """Data do agendamento escrita na observação, ou None. Sem ano, vale o ano de `ref` (a
    criação da ordem) — ou o seguinte, se a data cairia mais de 60 dias antes dela (ordem de
    dezembro agendada para janeiro)."""
    ref = ref or datetime.now()
    for trecho in _RE_AGENDA.finditer(unicodedata.normalize('NFKD', str(obs or '')).upper()):
        # "AGENDA ÀS 14H DO DIA 03/10": a 1ª DATA VÁLIDA depois da palavra, até 30 caracteres
        for m in _RE_DATA.finditer(trecho.group(1)):
            dt = _data(int(m.group(1)), int(m.group(2)), m.group(3), ref)
            if dt:
                return dt
    return None


def _data(d, mes, ano, ref):
    if ano:
        a = int(ano)
        a = a + 2000 if a < 100 else a
        try:
            return date(a, mes, d)
        except ValueError:
            return None
    for a in (ref.year, ref.year + 1):
        try:
            dt = date(a, mes, d)
        except ValueError:
            return None
        if (dt - ref.date()).days >= -60:
            return dt
    return None


def derivar_estado(r, agora):
    if r.get('cancelada_em'):
        return 'cancelada'
    if r.get('carga_id'):
        return 'carga'
    if r.get('ctrc_gerado') or r.get('manifesto'):
        return 'documento emitido'
    sit = str(r.get('situacao_ssw') or '')
    lim = r.get('limite_em')
    if sit == 'COMANDADA':
        return 'vencida sem documento' if (lim and lim < agora) else 'aguardando manifesto'
    if lim and lim < agora:
        return 'vencida sem documento'
    return 'sem veículo'


def classificar_ordem(cavalo, carreta, manifesto, cadastro, vendidas):
    """Frota / Agregado / Terceiro pela MESMA regra do robô (`embarques_auto.classificar`), para a
    tela nunca dizer uma coisa e o robô fazer outra (§20.6).

    As placas vêm do MANIFESTO quando ele existe — a ordem de coleta costuma trazer só o cavalo
    (NOD-000127 e UDI-000204 em 21/09: carreta `—` na ordem, `FWL6H09` e `AFX1G26` no manifesto),
    e sem a carreta um conjunto com cavalo de fora sairia como Terceiro mesmo com carreta Rizza.
    Sem cadastro (Power BI fora) devolve None, e a coluna fica em branco em vez de errada."""
    if cadastro is None:
        return None
    from embarques_auto import classificar
    if manifesto:
        # A fonte do robô: `placa_carreta` vazia aqui é truck rígido, e a régua dele já trata.
        cavalo = manifesto.get('placa_cavalo') or cavalo
        carreta = manifesto.get('placa_carreta') or carreta
        if not cavalo and not carreta:
            return None
        return classificar(cavalo, carreta, cadastro, vendidas)
    # Sem manifesto, as placas são as da ORDEM — e ali carreta vazia significa "não informada",
    # não "rígido". Classificar só pelo cavalo virava Terceiro o que era Agregado: medido em
    # 21/09/26, 24 dos 58 Terceiro tinham sido decididos assim (Gabriel: "muito agregado vai
    # acabar virando terceiro"). Então a ordem só classifica com as DUAS placas; senão, em branco.
    # Exceção (29/09/26): o CADASTRO diz que a placa é caminhão rígido (TRUCK/TOCO) — aí carreta
    # vazia é "não tem", não "não informada". UDI-000265 e CAR-002256 (trucks Rizza) ficavam "—".
    if cavalo and not carreta and _eh_rigido(cavalo, cadastro):
        return classificar(cavalo, None, cadastro, vendidas)
    if not cavalo or not carreta:
        return None
    return classificar(cavalo, carreta, cadastro, vendidas)


def _eh_rigido(placa, cadastro):
    """A placa é truck/toco NO CADASTRO (mesmo rótulo do `cavalo_tipo` do robô). Placa fora do
    cadastro não é rígido — na dúvida, a coluna fica em branco."""
    from embarques_auto import _placa, _tipo_cavalo
    v = cadastro.get(_placa(placa))
    return bool(v) and _tipo_cavalo(v) == 'Truck'


def atualizar(conn, dados, cadastro=None, ligacoes=None):
    """`dados` = dict da fita (coleta + cte + manifesto). Upsert por ordem; liga manifesto e carga;
    marca `sumiu_em` na ordem que saiu do relatório.
    `cadastro` = `embarques_auto.carregar_cadastro(token)`; sem ele o `tipo_frota` fica em branco.
    `ligacoes` = `manifestos_sem_ordem.ligacoes(token)`, a régua única (a mesma da aba Sem ordem).
    Sem ela (BI fora nesta rodada) a ligação cai no CTe da própria ordem e a ligação pela placa
    que a rodada anterior já sabia é PRESERVADA — uma rodada ruim não desfaz o que a boa achou."""
    import placas as pl
    from _locais import cnpj14
    from embarques_auto import _norm
    cur = conn.cursor()
    # 30/11/26: só o que falta, com lock_timeout — o DDL inteiro (com ALTERs) rodava a cada atualização do BI e
    # segurava a `embarques_programacao` (Torre, aba Ordens) em trava exclusiva até o COMMIT da fita
    import ddl_seguro
    ddl_seguro.garantir(cur, DDL)
    cte = {str(r.get('serie_numero_ctrc') or '').strip(): r for r in dados.get('cte', {}).values()}
    manifestos = dados.get('manifesto', {})        # já indexado por _norm(CHAVE_MANIFESTO)
    vendidas = frozenset()
    if cadastro is not None:
        try:
            from embarques_auto import _config
            vendidas = _config()['vendidas']
        except Exception:
            pass
    cur.execute("SELECT 1 FROM information_schema.columns WHERE table_name='embarques_cargas' AND column_name='coleta_origem'")
    tem_col = cur.fetchone() is not None
    cargas = {}
    if tem_col:
        cur.execute("SELECT coleta_origem, id, numero, status, coleta_via, manifesto_origem FROM embarques_cargas WHERE coleta_origem IS NOT NULL")
        cargas = {r[0]: r[1:] for r in cur.fetchall()}
    # N ordens -> 1 documento (a filial junta duas ordens num CTRC): a carga tambem se resolve pelo
    # manifesto, senao so a primeira ordem que casou mostra a carga (UDI-164/UDI-182, 15/09/26)
    cur.execute("SELECT manifesto_origem, id, numero, status FROM embarques_cargas WHERE manifesto_origem IS NOT NULL AND COALESCE(viagem_vazia, FALSE) = FALSE")
    por_man = {_norm(r[0]): r[1:] for r in cur.fetchall()}
    agora = agora_brt()                 # o limite é hora de Brasília — ver BRT no topo
    anterior = {}
    if ligacoes is None:
        cur.execute("SELECT coleta_origem, manifesto, manifesto_via, duplicada_de FROM embarques_programacao")
        anterior = {r[0]: r[1:] for r in cur.fetchall()}
    vistas = set()
    n = 0
    for r in dados.get('coleta', {}).values():
        k = f"{r.get('unidade')}-{r.get('numero')}"[:20]
        vistas.add(k)
        ctrc = _s(r.get('ctrc_gerado'), 20)
        dup = None
        if ligacoes is not None:
            # régua única: o manifesto desta ordem e, por ele, a carga do robô
            man, via = ligacoes['por_ordem'].get(k, (None, None))
            dup = ligacoes['concorrentes'].get(k, (None,))[0]
            cg = None
            if man and man in por_man:
                cid_, num_, st_ = por_man[man]
                cg = (cid_, num_, st_, via, man)
        else:
            cg = cargas.get(k)
            # manifesto: pelo CTe da coleta; sem CTe, o da carga ligada (ligacao por placa)
            man = _norm(cte[ctrc].get('primeiro_manifesto')) if ctrc and ctrc in cte else (cg[4] if cg and cg[4] else None)
            via = 'cte' if man and ctrc and ctrc in cte else (cg[3] if cg else None)
            ant = anterior.get(k)
            if not man and ant and ant[0]:
                man, via, dup = ant
            elif ant:
                dup = ant[2]
            if not cg and man and man in por_man:
                cid_, num_, st_ = por_man[man]
                cg = (cid_, num_, st_, 'manifesto', man)
        row = {
            'coleta_origem': k, 'unidade': _s(r.get('unidade'), 5), 'numero': _s(r.get('numero'), 10), 'tipo': _s(r.get('tipo'), 20),
            'situacao_ssw': _s(r.get('situacao'), 20), 'situacao_em': _dt(r.get('situacao_em')), 'limite_em': _dt(r.get('limite_em')),
            'cadastrada_em': _dt(r.get('cadastrada_em')), 'cadastrada_por': _s(r.get('cadastrada_por'), 40),
            'comandada_em': _dt(r.get('comandada_em')), 'comandada_por': _s(r.get('comandada_por'), 40),
            'coletada_em': _dt(r.get('coletada_em')), 'coletada_por': _s(r.get('coletada_por'), 40),
            'cancelada_em': _dt(r.get('cancelada_em')), 'cancelada_por': _s(r.get('cancelada_por'), 40),
            'solicitante': _s(r.get('solicitante'), 60), 'motorista': _s(r.get('motorista'), 80),
            'cavalo': pl.mercosul(str(r.get('veiculo') or '')) or None, 'carreta': pl.mercosul(str(r.get('veiculo_2') or '')) or None,
            'reme_cnpj': cnpj14(r.get('reme_cnpj')), 'reme_nome': _s(r.get('reme_nome'), 160), 'reme_endereco': _s(r.get('reme_endereco'), 200),
            'reme_cep': _s(r.get('reme_cep'), 9), 'reme_cidade': _s(r.get('reme_cidade'), 80),
            'dest_cnpj': cnpj14(r.get('dest_cnpj')), 'dest_nome': _s(r.get('dest_nome'), 160), 'dest_cidade': _s(r.get('dest_cidade'), 80), 'dest_uf': _s(r.get('dest_uf'), 2),
            'ctrc_gerado': ctrc, 'manifesto': man, 'manifesto_via': via if man else None,
            'duplicada_de': dup if not man else None,
            'carga_id': cg[0] if cg else None, 'carga_numero': cg[1] if cg else None, 'carga_status': cg[2] if cg else None,
            'carga_via': cg[3] if cg else None,
            'embarcador': _s(r.get('comandada_por') or r.get('cadastrada_por'), 40),
            'obs': _s(' | '.join(str(r.get(c)).strip() for c in ('obs1', 'obs2', 'obs3')
                                 if str(r.get(c) or '').strip()), 300),
        }
        row['agendamento'] = ler_agendamento(row['obs'], row['cadastrada_em'] or row['comandada_em'])
        row['tipo_frota'] = classificar_ordem(row['cavalo'], row['carreta'],
                                              manifestos.get(man) if man else None,
                                              cadastro, vendidas)
        row['estado'] = derivar_estado(row, agora)
        cols = list(row.keys())
        # tipo_frota: uma rodada sem cadastro (Power BI fora) não pode apagar o que a anterior soube
        sets = ', '.join(f'{c}=COALESCE(EXCLUDED.{c}, embarques_programacao.{c})' if c == 'tipo_frota'
                         else f'{c}=EXCLUDED.{c}' for c in cols if c != 'coleta_origem')
        cur.execute(f"INSERT INTO embarques_programacao ({', '.join(cols)}) VALUES ({', '.join(['%s']*len(cols))}) "
                    f"ON CONFLICT (coleta_origem) DO UPDATE SET {sets}, ultima_vez=NOW(), sumiu_em=NULL",
                    [row[c] for c in cols])
        n += 1
    # ordem que estava e não veio mais: o 157 só guarda ~14 dias, então "sumiu" = saiu da janela
    # OU foi apagada. Marca o instante e preserva a linha — é o histórico que o SSW não tem.
    if vistas:
        cur.execute("UPDATE embarques_programacao SET sumiu_em = COALESCE(sumiu_em, NOW()) WHERE NOT (coleta_origem = ANY(%s))", (list(vistas),))
    conn.commit()
    cur.execute("SELECT estado, count(*) FROM embarques_programacao WHERE sumiu_em IS NULL GROUP BY 1 ORDER BY 2 DESC")
    return n, cur.fetchall()
