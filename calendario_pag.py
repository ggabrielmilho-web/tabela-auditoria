"""Calendário de pagamento dos saldos (18/12/2026, pedido do Gabriel).

O ciclo normal da semana é TERÇA corta (último dia em que o comprovante lançado no SSW conta), QUARTA valida (a 475
pelo painel) e QUINTA paga. Feriado cai em qualquer dia da semana, então as datas de cada semana deixam de ser fixas:

- os DIAS SEM EXPEDIENTE vêm prontos (feriados nacionais + 24/12 e 31/12, sem pagamento) e quem tem a permissão marca
  ou desmarca outros (feriado de Uberlândia, por exemplo);
- numa semana em que algum desses dias mexe nas datas, o painel SUGERE: paga no dia útil anterior à quinta, valida no
  dia útil anterior ao pagamento e corta no dia antes da validação. A sugestão só vale depois que alguém APROVA
  (decisão do Gabriel: "se vier uma sugestão sua, precisa aprovar");
- quem tem a permissão também pode LANÇAR as datas de uma semana direto — aí já vale (quem lançou já decidiu).
Sem aprovação nem lançamento, a semana segue o ciclo normal.

A semana é identificada pela QUINTA normal dela (`quinta`): é essa a chave que o resto do código usa (o lote, a regra dos
7 dias, os cards). A data REAL de pagamento (`pagamento(q)`) só aparece onde importa: no robô da 475, na tela e na conta
da regra dos 7 dias. O pagamento fica sempre entre a segunda e a quinta da mesma semana (nunca depois da quinta).

Tudo é registro: nada se apaga; vale a linha mais nova de cada semana / de cada dia.
"""
import threading
import time
from datetime import date, datetime, timedelta

QUINTA = 3                      # date.weekday() da quinta
TTL_S = 30                      # o painel relê o calendário do banco no máximo a cada 30 s (a gravação limpa na hora)
SEMANAS_TELA = 8
AVISO_DIAS = 14                 # sugestão sem aprovação aparece como aviso na aba Saldos a partir de 2 semanas antes
PAGAMENTO_ANTES_MAX = 3         # o pagamento vai até a segunda da mesma semana (quinta - 3)

DDL = """
CREATE TABLE IF NOT EXISTS comprov_cal_dia (
    id             BIGSERIAL PRIMARY KEY,
    dia            DATE NOT NULL,
    sem_expediente BOOLEAN NOT NULL,
    descricao      VARCHAR(120),
    por            VARCHAR(80),
    em             TIMESTAMP NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS ix_comprov_cal_dia ON comprov_cal_dia (dia, id DESC);
CREATE TABLE IF NOT EXISTS comprov_cal_semana (
    id         BIGSERIAL PRIMARY KEY,
    quinta     DATE NOT NULL,
    pagamento  DATE,
    validacao  DATE,
    corte      DATE,
    origem     VARCHAR(12) NOT NULL,
    motivo     VARCHAR(400),
    por        VARCHAR(80),
    em         TIMESTAMP NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS ix_comprov_cal_semana ON comprov_cal_semana (quinta, id DESC);
"""
ORIGENS = {'manual': 'lançado', 'sugestao': 'sugestão aprovada', 'normal': 'voltou ao normal'}

_ESTADO = {'em': 0.0, 'dias': {}, 'semanas': {}}
_TRAVA = threading.Lock()
_GET_DB = None


def configurar(get_db):
    """O server.py passa a conexão. Sem ela (robôs, testes), o calendário é só o padrão: nenhuma semana muda."""
    global _GET_DB
    _GET_DB = get_db
    invalidar()


def invalidar():
    _ESTADO['em'] = 0.0


def ler(cur):
    """Os registros em vigor: {dia: (sem_expediente, descricao, por, em)} e {quinta: {...}}. Sem as tabelas, vazio."""
    cur.execute("SELECT to_regclass('comprov_cal_dia') IS NOT NULL, to_regclass('comprov_cal_semana') IS NOT NULL")
    tem_dia, tem_sem = cur.fetchone()
    dias, semanas = {}, {}
    if tem_dia:
        cur.execute("""SELECT DISTINCT ON (dia) dia, sem_expediente, descricao, por, em FROM comprov_cal_dia
                        ORDER BY dia, id DESC""")
        dias = {r[0]: (r[1], r[2], r[3], r[4]) for r in cur.fetchall()}
    if tem_sem:
        cur.execute("""SELECT DISTINCT ON (quinta) quinta, pagamento, validacao, corte, origem, motivo, por, em
                         FROM comprov_cal_semana ORDER BY quinta, id DESC""")
        for q, pg, va, co, orig, mot, por, em in cur.fetchall():
            semanas[q] = {'pagamento': pg, 'validacao': va, 'corte': co, 'origem': orig, 'motivo': mot, 'por': por,
                          'em': em}
    return dias, semanas


def _cal():
    if _GET_DB is None:
        return {}, {}
    with _TRAVA:
        if time.time() - _ESTADO['em'] > TTL_S:
            conn = _GET_DB()
            try:
                with conn.cursor() as cur:
                    _ESTADO['dias'], _ESTADO['semanas'] = ler(cur)
            finally:
                conn.close()
            _ESTADO['em'] = time.time()
        return _ESTADO['dias'], _ESTADO['semanas']


# ── dias sem expediente ─────────────────────────────────────────────────────────────────────────────────────────
def pascoa(ano):
    """Domingo de Páscoa (algoritmo de Meeus/Jones/Butcher)."""
    a, b, c = ano % 19, ano // 100, ano % 100
    d, e = b // 4, b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    mes = (h + l - 7 * m + 114) // 31
    return date(ano, mes, (h + l - 7 * m + 114) % 31 + 1)


def padrao(ano):
    """Os dias sem expediente que já vêm marcados: feriados nacionais, Carnaval, Sexta-feira Santa e Corpus Christi
    (os bancos não abrem) e as vésperas de Natal e Ano Novo (decisão do Gabriel: não se paga). Quem tem a permissão
    pode desmarcar qualquer um."""
    p = pascoa(ano)
    return {date(ano, 1, 1): 'Confraternização Universal', p - timedelta(days=48): 'Carnaval',
            p - timedelta(days=47): 'Carnaval', p - timedelta(days=2): 'Sexta-feira Santa',
            date(ano, 4, 21): 'Tiradentes', date(ano, 5, 1): 'Dia do Trabalho', p + timedelta(days=60): 'Corpus Christi',
            date(ano, 9, 7): 'Independência', date(ano, 10, 12): 'Nossa Senhora Aparecida', date(ano, 11, 2): 'Finados',
            date(ano, 11, 15): 'Proclamação da República', date(ano, 11, 20): 'Consciência Negra',
            date(ano, 12, 24): 'Véspera de Natal (sem pagamento)', date(ano, 12, 25): 'Natal',
            date(ano, 12, 31): 'Véspera de Ano Novo (sem pagamento)'}


def dia_info(d, dias=None):
    """(sem expediente?, descrição, origem) do dia: o registro manual vale sobre o padrão; fim de semana nunca tem."""
    dias = _cal()[0] if dias is None else dias
    if d.weekday() >= 5:
        return True, 'fim de semana', 'fim_de_semana'
    if d in dias:
        sem, desc, _, _ = dias[d]
        return bool(sem), desc or padrao(d.year).get(d) or ('sem expediente' if sem else 'com expediente'), 'cadastro'
    desc = padrao(d.year).get(d)
    return (True, desc, 'padrao') if desc else (False, None, None)


def sem_expediente(d, dias=None):
    return dia_info(d, dias)[0]


def _util_antes(d, dias):
    d -= timedelta(days=1)
    while sem_expediente(d, dias):
        d -= timedelta(days=1)
    return d


# ── as datas de cada semana ─────────────────────────────────────────────────────────────────────────────────────
def quinta_da(d):
    """A semana de um dia: a quinta normal dela (o próprio dia, se for quinta; senão a quinta seguinte)."""
    d = d if isinstance(d, date) and not isinstance(d, datetime) else date.fromisoformat(str(d)[:10])
    return d + timedelta(days=(QUINTA - d.weekday()) % 7)


def _q(q):
    return quinta_da(q)


def normal(q):
    q = _q(q)
    return {'pagamento': q, 'validacao': q - timedelta(days=1), 'corte': q - timedelta(days=2)}


def sugestao(q, dias=None):
    """Paga no dia útil anterior à quinta (se ela não tiver expediente), valida no dia útil anterior ao pagamento e
    corta no dia antes da validação (o robô roda todo dia, então o corte pode cair num dia sem expediente)."""
    q, dias = _q(q), (_cal()[0] if dias is None else dias)
    pag = q
    while sem_expediente(pag, dias):
        pag -= timedelta(days=1)
    val = _util_antes(pag, dias)
    return {'pagamento': pag, 'validacao': val, 'corte': val - timedelta(days=1)}


def semana(q, cal=None):
    """As datas EM VIGOR da semana + a situação: 'normal' · 'pendente' (há sugestão diferente do normal, sem aprovação:
    vale o normal) · 'aprovado' · 'lancado'."""
    q = _q(q)
    dias, semanas = cal or _cal()
    reg = semanas.get(q)
    sug, nor = sugestao(q, dias), normal(q)
    if reg and reg['origem'] in ('manual', 'sugestao'):
        datas, sit = {k: reg[k] for k in ('pagamento', 'validacao', 'corte')}, ('lancado' if reg['origem'] == 'manual'
                                                                              else 'aprovado')
    else:
        datas, sit = nor, ('pendente' if sug != nor else 'normal')
    return {'quinta': q, **datas, 'situacao': sit, 'sugestao': sug, 'registro': reg}


def pagamento(q):
    return semana(q)['pagamento']


def validacao(q):
    return semana(q)['validacao']


def corte(q):
    return semana(q)['corte']


def semana_atual(hoje):
    """A semana em andamento: a da próxima quinta; se o pagamento dela já passou (pagou antes da quinta), a seguinte."""
    q = quinta_da(hoje)
    return q if pagamento(q) >= hoje else q + timedelta(days=7)


def pagamentos(de, ate):
    """{quinta ISO: pagamento ISO} das semanas entre `de` e `ate` (para a tela traduzir a chave na data real)."""
    q, out, cal = quinta_da(de), {}, _cal()
    while q <= ate:
        out[q.isoformat()] = semana(q, cal)['pagamento'].isoformat()
        q += timedelta(days=7)
    return out


def pode_sair(emissao, dias_min):
    """A 1ª semana (a quinta dela) a pelo menos `dias_min` dias da emissão (regra dos 7 dias, 03/12/2026). Conta até a
    QUINTA da semana, nunca até o pagamento real: 21/12/2026 (usuário) "a questão das datas especiais não muda a regra
    dos 7 dias" — numa semana com feriado o saldo sai no dia aprovado, mas entra nela quem entraria na quinta."""
    return quinta_da(date.fromisoformat(str(emissao)[:10]) + timedelta(days=dias_min))


# ── tela e gravação ─────────────────────────────────────────────────────────────────────────────────────────────
def _iso(d):
    return d.isoformat() if d else None


def painel(cur, hoje):
    """O quadro da aba Saldos: as próximas semanas, os dias sem expediente dos próximos 12 meses e os avisos."""
    cal = ler(cur)
    q0 = semana_atual(hoje)
    sem = []
    for i in range(SEMANAS_TELA):
        s = semana(q0 + timedelta(days=7 * i), cal)
        reg = s['registro']
        motivos = sorted({dia_info(d, cal[0])[1] for d in (s['quinta'] - timedelta(days=n) for n in range(4))
                          if sem_expediente(d, cal[0]) and d.weekday() < 5})
        sem.append({'quinta': _iso(s['quinta']), 'pagamento': _iso(s['pagamento']), 'validacao': _iso(s['validacao']),
                    'corte': _iso(s['corte']), 'situacao': s['situacao'], 'feriados': motivos,
                    'sugestao': {k: _iso(v) for k, v in s['sugestao'].items()},
                    'sugestao_mudou': bool(reg and reg['origem'] == 'sugestao'
                                           and any(reg[k] != s['sugestao'][k] for k in s['sugestao'])),
                    'registro': {'origem': reg['origem'], 'motivo': reg['motivo'], 'por': reg['por'],
                                 'em': _iso(reg['em'])} if reg else None})
    fim = hoje + timedelta(days=366)
    dias = []
    for ano in range(hoje.year, fim.year + 1):
        for d in sorted(set(padrao(ano)) | {x for x in cal[0] if x.year == ano}):
            if hoje <= d <= fim and d.weekday() < 5:
                sem_, desc, orig = dia_info(d, cal[0])
                r = cal[0].get(d)
                dias.append({'dia': d.isoformat(), 'sem_expediente': sem_, 'descricao': desc, 'origem': orig,
                             'padrao': padrao(ano).get(d), 'por': r[2] if r else None, 'em': _iso(r[3]) if r else None})
    aviso = [s for s in sem if s['situacao'] == 'pendente'
             and date.fromisoformat(s['sugestao']['corte']) <= hoje + timedelta(days=AVISO_DIAS)]
    return {'semanas': sem, 'dias': dias, 'aviso': aviso, 'hoje': hoje.isoformat(), 'atual': q0.isoformat()}


def historico(cur, q):
    cur.execute("SELECT to_regclass('comprov_cal_semana') IS NOT NULL")
    if not cur.fetchone()[0]:
        return []
    cur.execute("""SELECT pagamento, validacao, corte, origem, motivo, por, em FROM comprov_cal_semana
                    WHERE quinta = %s ORDER BY id DESC""", (_q(q),))
    return [{'pagamento': _iso(r[0]), 'validacao': _iso(r[1]), 'corte': _iso(r[2]), 'origem': r[3], 'motivo': r[4],
             'por': r[5], 'em': _iso(r[6])} for r in cur.fetchall()]


def _garantir(cur):
    import ddl_seguro
    ddl_seguro.garantir(cur, DDL)


def _data(v, nome):
    try:
        return date.fromisoformat(str(v or '')[:10])
    except ValueError:
        raise ValueError(f'Data de {nome} inválida.')


def validar(q, pag, val, cor, dias=None):
    """As três datas de uma semana fazem sentido? → mensagem do problema ou None."""
    q = _q(q)
    if not (q - timedelta(days=PAGAMENTO_ANTES_MAX) <= pag <= q):
        return f'O pagamento tem de ficar entre {q - timedelta(days=PAGAMENTO_ANTES_MAX):%d/%m} e {q:%d/%m} (a semana desta quinta).'
    if sem_expediente(pag, dias):
        return f'{pag:%d/%m} não tem expediente: escolha outro dia para o pagamento.'
    if not val < pag:
        return 'A validação (475) tem de ser antes do pagamento.'
    if sem_expediente(val, dias):
        return f'{val:%d/%m} não tem expediente: escolha outro dia para a validação.'
    if not cor < val:
        return 'O corte tem de ser antes do dia da validação.'
    anterior = semana(q - timedelta(days=7))
    if not cor > anterior['validacao']:
        return f'O corte tem de ser depois da validação da semana anterior ({anterior["validacao"]:%d/%m}).'
    return None


def lancar(cur, q, pag, val, cor, motivo, por):
    q = _q(q)
    pag, val, cor = _data(pag, 'pagamento'), _data(val, 'validação'), _data(cor, 'corte')
    motivo = (motivo or '').strip()[:400]
    if not motivo:
        raise ValueError('Escreva o motivo (fica no histórico).')
    _garantir(cur)
    erro = validar(q, pag, val, cor, ler(cur)[0])
    if erro:
        raise ValueError(erro)
    cur.execute("""INSERT INTO comprov_cal_semana (quinta, pagamento, validacao, corte, origem, motivo, por)
                   VALUES (%s, %s, %s, %s, 'manual', %s, %s)""", (q, pag, val, cor, motivo, (por or '')[:80] or None))
    invalidar()


def aprovar(cur, q, por, motivo=None):
    """Aprova a sugestão de AGORA da semana (as datas ficam gravadas: se o cadastro de dias mudar depois, a semana
    aprovada não muda sozinha — a tela avisa que a sugestão mudou)."""
    q = _q(q)
    _garantir(cur)
    dias = ler(cur)[0]
    s = sugestao(q, dias)
    if s == normal(q):
        raise ValueError('Esta semana não tem sugestão: segue o ciclo normal.')
    erro = validar(q, s['pagamento'], s['validacao'], s['corte'], dias)
    if erro:
        raise ValueError(f'A sugestão não fecha ({erro}) — lance as datas à mão.')
    cur.execute("""INSERT INTO comprov_cal_semana (quinta, pagamento, validacao, corte, origem, motivo, por)
                   VALUES (%s, %s, %s, %s, 'sugestao', %s, %s)""",
                (q, s['pagamento'], s['validacao'], s['corte'], ((motivo or '').strip() or 'sugestão aprovada')[:400],
                 (por or '')[:80] or None))
    invalidar()


def voltar_normal(cur, q, motivo, por):
    q = _q(q)
    motivo = (motivo or '').strip()[:400]
    if not motivo:
        raise ValueError('Escreva o motivo (fica no histórico).')
    _garantir(cur)
    cur.execute("""INSERT INTO comprov_cal_semana (quinta, origem, motivo, por) VALUES (%s, 'normal', %s, %s)""",
                (q, motivo, (por or '')[:80] or None))
    invalidar()


def marcar_dia(cur, dia, sem_exp, descricao, por):
    d = _data(dia, 'dia')
    if d.weekday() >= 5:
        raise ValueError('Fim de semana já não tem expediente.')
    _garantir(cur)
    cur.execute("""INSERT INTO comprov_cal_dia (dia, sem_expediente, descricao, por) VALUES (%s, %s, %s, %s)""",
                (d, bool(sem_exp), ((descricao or '').strip() or None) and descricao.strip()[:120],
                 (por or '')[:80] or None))
    invalidar()
