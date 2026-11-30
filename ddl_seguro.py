# -*- coding: utf-8 -*-
"""DDL de "garantir schema" que não trava o banco (30/11/2026).

O INCIDENTE. `ALTER TABLE ... ADD COLUMN IF NOT EXISTS` pede trava EXCLUSIVA da tabela mesmo quando a
coluna já existe (o mesmo vale para `CREATE INDEX IF NOT EXISTS`, que pede SHARE). Enquanto essa trava
espera — atrás de qualquer leitura longa — TODA leitura nova da tabela entra na fila atrás dela, cada uma
segurando uma conexão. Em 22/10/26 (coleta da Insignia) e em 30/11/26 às 10:15 (preparo da âncora no
motor, atrás de um motor de teste com transação longa) isso acabou em "too many clients" e as telas de
Embarques pararam. E como o DDL roda DENTRO da transação de quem chama (robô diário, fita, motor), a
trava exclusiva ficava segura até o COMMIT dele — minutos com a tabela fechada a cada atualização do BI.

A REGRA. Cada comando só roda se o que ele cria ainda NÃO existe (consulta ao catálogo, que não trava
nada). No dia a dia tudo já existe e nenhum ALTER é emitido. Quando falta, roda com `lock_timeout`:
sem a trava em LOCK_TIMEOUT, o comando falha (a transação de quem chamou aborta e a rodada seguinte tenta
de novo) em vez de enfileirar o banco inteiro atrás dele. Comandos que a regra não reconhece rodam sempre,
também com o limite.

Use: `ddl_seguro.garantir(cur, DDL)` no lugar de `cur.execute(DDL)` — o texto pode ter vários comandos
separados por `;` e comentários `--`.
"""
import re

LOCK_TIMEOUT = '3s'

_RE_COL = re.compile(r'^ALTER\s+TABLE\s+(\w+)\s+ADD\s+COLUMN\s+IF\s+NOT\s+EXISTS\s+(\w+)', re.I)
_RE_IDX = re.compile(r'^CREATE\s+(?:UNIQUE\s+)?INDEX\s+IF\s+NOT\s+EXISTS\s+(\w+)', re.I)
_RE_TAB = re.compile(r'^CREATE\s+TABLE\s+IF\s+NOT\s+EXISTS\s+(\w+)', re.I)


def comandos(ddl):
    """Os comandos do texto, sem comentários `--` e sem os vazios."""
    sem_coment = '\n'.join(re.sub(r'--.*$', '', linha) for linha in ddl.splitlines())
    return [c.strip() for c in sem_coment.split(';') if c.strip()]


def ja_existe(cur, cmd):
    """True/False para coluna, índice e tabela; None quando o comando não é de "garantir" (roda sempre)."""
    m = _RE_COL.match(cmd)
    if m:
        cur.execute("SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema() "
                    "AND table_name = %s AND column_name = %s", (m.group(1).lower(), m.group(2).lower()))
        return cur.fetchone() is not None
    m = _RE_IDX.match(cmd)
    if m:
        cur.execute("SELECT 1 FROM pg_indexes WHERE schemaname = current_schema() AND indexname = %s",
                    (m.group(1).lower(),))
        return cur.fetchone() is not None
    m = _RE_TAB.match(cmd)
    if m:
        cur.execute("SELECT 1 FROM information_schema.tables WHERE table_schema = current_schema() "
                    "AND table_name = %s", (m.group(1).lower(),))
        return cur.fetchone() is not None
    return None


def garantir(cur, ddl):
    """Roda só os comandos de `ddl` cujo objeto ainda não existe, com `lock_timeout`. Devolve os que rodaram
    (lista vazia = nada faltava, nenhuma trava pedida). Exceção de trava sobe para quem chamou."""
    faltam = [c for c in comandos(ddl) if not ja_existe(cur, c)]
    if not faltam:
        return []
    cur.execute("SHOW lock_timeout")
    antes = cur.fetchone()[0]
    cur.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'")
    for c in faltam:
        cur.execute(c)
    cur.execute("SET LOCAL lock_timeout = %s", (antes,))   # o resto da transação de quem chamou fica como era
    return faltam
