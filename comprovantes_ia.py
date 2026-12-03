# -*- coding: utf-8 -*-
"""COMPROVANTES — etapa 3: a conferência de cada imagem pela IA (18–19/11/2026).

Cada imagem que o robô trouxe do SSW (`comprov_imagem`) é lida UMA vez, ÀS CEGAS, pelo Claude Sonnet 5.5: o
pedido não leva o número esperado (com o dado junto o modelo "ancora" e confirma o que não está lá — medido nos
testes de 16–17/11). Vão a imagem inteira e 3 faixas ampliadas 2× (letra pequena e escrita à mão). A resposta vem
num JSON de formato garantido (saída estruturada) e fica em `comprov_imagem.leitura`.

A comparação com o CT-e é no CÓDIGO (`conferir`), com as travas que os testes pediram:
  - só vale DACTE ou canhoto de NF — o "comprovante" de um CT-e era a folha do MANIFESTO carimbada, que lista CT-e;
  - cada CT-e precisa achar o PRÓPRIO nº de DACTE (foto de lote não vale para quem não aparece nela);
  - a NF do DACTE vem na chave da NF-e (44 dígitos → nº nas posições 26–34);
  - o BI guarda UMA NF por CT-e; o DACTE lista todas → as NFs do CT-e são as duas fontes juntas;
  - DACTE certo sem canhoto, ou com canhoto de só parte das NFs = **canhoto da NF pendente** (decisão do usuário em
    17/11: não mudar a regra de cliente nenhum; a Nestlé, que manda só o DACTE carimbado, fica pendente);
  - sem assinatura nem carimbo = não bate.
Recusa da IA: `fallbacks: "default"` (outro modelo tenta); se ainda assim recusar, o CT-e fica para conferir à mão.
"""
import base64
import io
import json
import os
import re
from datetime import datetime, timezone

MODELO = os.getenv('COMPROV_IA_MODELO', 'claude-sonnet-5-5')
ESFORCO = os.getenv('COMPROV_IA_ESFORCO', 'medium')          # o que os testes usaram (Sonnet + faixas: 10/10)

PROMPT = """Você lê comprovantes de entrega de uma transportadora. A primeira imagem é o comprovante inteiro; as outras
são a MESMA imagem cortada em 3 faixas (topo, meio, base) e ampliada, para ler as letras pequenas e a escrita à mão.

O comprovante costuma ser o DACTE (documento auxiliar do CT-e) assinado/carimbado pelo recebedor, às vezes com o
canhoto da nota fiscal junto, às vezes só o canhoto da NF. Pode também ser outro papel (manifesto/DAMDFE, lista,
romaneio) — nesse caso diga qual em "documento" e NÃO preencha números de CT-e com números de outros documentos.
O canhoto da NF costuma vir de lado (o número da NF escrito na vertical, "NF-e Nº ... SÉRIE ...").

Transcreva SÓ o que está escrito. Não deduza nada. Campo de texto que não dá para ler: string vazia.
- ctes: o nº (e a série) do CT-e impresso no cabeçalho do DACTE — não o nº do manifesto nem o da coleta.
- nfs_documentos_originarios: as NFs citadas no DACTE (quadro "documentos originários" ou "chaves NF-e"); se só
  houver a chave de 44 dígitos, copie a chave inteira.
- canhotos_nf: o nº de cada canhoto de NF que aparece na imagem (o canhoto destacável da nota, não o DACTE).
- datas_escritas: as datas escritas à mão ou carimbadas (chegada, saída, recebimento)."""

ESQUEMA = {
    'type': 'object',
    'properties': {
        'documento': {'type': 'string', 'enum': ['DACTE', 'canhoto NF', 'DACTE + canhoto NF', 'manifesto', 'outro']},
        'ctes': {'type': 'array', 'items': {
            'type': 'object', 'properties': {'serie': {'type': 'string'}, 'numero': {'type': 'string'}},
            'required': ['serie', 'numero'], 'additionalProperties': False}},
        'nfs_documentos_originarios': {'type': 'array', 'items': {'type': 'string'}},
        'canhotos_nf': {'type': 'array', 'items': {
            'type': 'object', 'properties': {'serie': {'type': 'string'}, 'numero': {'type': 'string'}},
            'required': ['serie', 'numero'], 'additionalProperties': False}},
        'tem_assinatura': {'type': 'boolean'},
        'tem_carimbo': {'type': 'boolean'},
        'nome_recebedor': {'type': 'string'},
        'datas_escritas': {'type': 'array', 'items': {'type': 'string'}},
        'legivel': {'type': 'boolean'},
        'observacao': {'type': 'string'},
    },
    'required': ['documento', 'ctes', 'nfs_documentos_originarios', 'canhotos_nf', 'tem_assinatura', 'tem_carimbo',
                 'nome_recebedor', 'datas_escritas', 'legivel', 'observacao'],
    'additionalProperties': False,
}


# ── a leitura ────────────────────────────────────────────────────────────────────────────────────────
def faixas(b):
    """A imagem inteira em 3 faixas horizontais (com 20 px de sobra), ampliadas 2× — JPEG em base64."""
    from PIL import Image
    im = Image.open(io.BytesIO(b)).convert('RGB')
    w, h = im.size
    out = []
    for i in range(3):
        y0, y1 = max(0, int(h * i / 3) - 20), min(h, int(h * (i + 1) / 3) + 20)
        f = im.crop((0, y0, w, y1)).resize((w * 2, (y1 - y0) * 2), Image.LANCZOS)
        buf = io.BytesIO()
        f.save(buf, 'JPEG', quality=90)
        out.append(base64.b64encode(buf.getvalue()).decode())
    return out


def _bloco(b64):
    return {'type': 'image', 'source': {'type': 'base64', 'media_type': 'image/jpeg', 'data': b64}}


def ler(client, b):
    """Lê UMA imagem (bytes JPEG). → dict da leitura, com `_modelo` e `_uso`; recusa → {'_recusa': ...}."""
    conteudo = [_bloco(base64.b64encode(b).decode())] + [_bloco(f) for f in faixas(b)]
    conteudo.append({'type': 'text', 'text': PROMPT})
    r = client.beta.messages.create(
        model=MODELO, max_tokens=16000,
        betas=['server-side-fallback-2026-07-01'], fallbacks='default',
        output_config={'effort': ESFORCO, 'format': {'type': 'json_schema', 'schema': ESQUEMA}},
        messages=[{'role': 'user', 'content': conteudo}])
    uso = {'entrada': r.usage.input_tokens, 'saida': r.usage.output_tokens}
    if r.stop_reason == 'refusal':
        cat = getattr(r.stop_details, 'category', None) if r.stop_details else None
        return {'_recusa': cat or 'sem categoria', '_modelo': r.model, '_uso': uso}
    txt = next((x.text for x in r.content if x.type == 'text'), '')
    d = json.loads(txt)
    d['_modelo'] = r.model
    d['_uso'] = uso
    return d


# ── a comparação (no código) ─────────────────────────────────────────────────────────────────────────
def nf_de(s):
    """Nº da NF: a chave de 44 dígitos traz o número nas posições 26–34; senão os dígitos."""
    d = re.sub(r'\D', '', str(s or ''))
    if len(d) == 44:
        return str(int(d[25:34]))
    return str(int(d)) if d else None


def conferir(leituras, cte, exige):
    """As leituras de todas as imagens do CT-e × o CT-e do sistema (`cte`: nf, num do DACTE). → (veredito, motivo)
    ok · canhoto_pendente · divergente · ilegivel. `exige`: nf_cte (canhoto da NF + DACTE) ou nf (só o canhoto)."""
    ls = [l for l in leituras if l and not l.get('_recusa') and not l.get('_erro')]
    if not ls:
        return 'ilegivel', 'a IA não leu nenhuma imagem deste CT-e — conferir à mão'
    if not any(l.get('legivel') for l in ls):
        return 'ilegivel', 'imagem ilegível — conferir à mão'
    docs = {l.get('documento') for l in ls}
    validos = [l for l in ls if l.get('documento') in ('DACTE', 'canhoto NF', 'DACTE + canhoto NF')]
    if not validos:
        return 'divergente', f"a imagem não é DACTE nem canhoto de NF ({', '.join(sorted(d or '?' for d in docs))})"
    com_dacte = [l for l in validos if 'DACTE' in (l.get('documento') or '')]
    ctes = {nf_de(x.get('numero')) for l in com_dacte for x in (l.get('ctes') or [])} - {None}
    canh = {nf_de(x.get('numero')) for l in validos for x in (l.get('canhotos_nf') or [])} - {None}
    dacte_nfs = {nf_de(x) for l in com_dacte for x in (l.get('nfs_documentos_originarios') or [])} - {None}
    assinado = any(l.get('tem_assinatura') or l.get('tem_carimbo') for l in validos)
    nf, num = nf_de(cte.get('nf')), nf_de(cte.get('num'))
    nfs = (dacte_nfs | {nf}) - {None}
    if not assinado:
        return 'divergente', 'sem assinatura nem carimbo'
    if ctes and num and num not in ctes:
        return 'divergente', f"o DACTE da imagem é o {', '.join(sorted(ctes))}, não o {num}"
    if canh and nfs and not (canh & nfs):
        return 'divergente', (f"o canhoto é da NF {', '.join(sorted(canh))}, que não é deste CT-e "
                              f"(NF {', '.join(sorted(nfs))})")
    dacte_ok = bool(num) and num in ctes
    if exige == 'nf_cte' and not dacte_ok:
        if not com_dacte:
            return 'divergente', 'falta o DACTE (só veio o canhoto da NF)'
        return 'divergente', ('o nº do DACTE não aparece na imagem' if not num else
                              f"o nº do DACTE {num} não aparece na imagem")
    sem = nfs - canh
    if not canh:
        return 'canhoto_pendente', (f"DACTE {num} carimbado/assinado, sem canhoto da NF" if dacte_ok
                                    else 'sem canhoto da NF')
    if sem:
        return 'canhoto_pendente', (f"canhoto da NF {', '.join(sorted(canh & nfs))}; falta o da NF "
                                    f"{', '.join(sorted(sem))}")
    return 'ok', (f"DACTE {num} + canhoto da NF {', '.join(sorted(canh))}" if exige == 'nf_cte'
                  else f"canhoto da NF {', '.join(sorted(canh))}")


# ── banco ────────────────────────────────────────────────────────────────────────────────────────────
def imagens_a_ler(cur, limite, ctrcs):
    """As imagens ainda não lidas dos CT-e em `ctrcs` (os dos saldos programados). Foto de saldo que já foi pago
    não é lida: não serve para nada (03/12/2026 — a 1ª rodada leu o acumulado desde 17/11)."""
    if not ctrcs:
        return []
    cur.execute("""SELECT i.sha256, i.arquivo FROM comprov_imagem i
                    WHERE i.leitura IS NULL
                      AND i.sha256 IN (SELECT unnest(imagens) FROM comprov_cte WHERE ctrc = ANY(%s))
                    ORDER BY i.recebida_em LIMIT %s""", (sorted(ctrcs), limite))
    return cur.fetchall()


def ctes_da_fila(pacote, regs, grupos):
    """Os CT-e (sem pontuação) que pedem comprovante a algum saldo programado — o que vale a pena a IA ler."""
    import comprovantes as cp
    out = set()
    for f in pacote['fila']:
        if f['tipo_pag'] != 'saldo':
            continue
        c = pacote['ctrbs'].get(f['ctrb']) or {}
        for ce in c.get('ctes') or []:
            e = pacote['ctes'].get(ce) or {}
            if (e.get('tipo') or '').upper() in cp.SEM_ENTREGA or cp.primeira_perna(c, e):
                continue
            if cp._exige_de(cp.chave_cliente(e.get('cnpj'), e.get('pag'), grupos), regs) == 'nenhum':
                continue
            out.add(cp._doc(e.get('cte') or ce))
    return out


def gravar_leitura_ia(cur, sha, leitura):
    cur.execute("UPDATE comprov_imagem SET leitura = %s, modelo = %s, lida_em = NOW() WHERE sha256 = %s",
                (json.dumps(leitura, ensure_ascii=False), leitura.get('_modelo'), sha))


def ctes_a_conferir(cur):
    """CT-e com comprovante e sem veredito, cujas imagens já foram todas lidas pela IA."""
    cur.execute("""SELECT c.ctrc, c.imagens, array_agg(i.leitura) AS leituras
                     FROM comprov_cte c JOIN comprov_imagem i ON i.sha256 = ANY(c.imagens)
                    WHERE c.tem_comprovante AND c.veredito IS NULL AND cardinality(c.imagens) > 0
                    GROUP BY c.ctrc, c.imagens
                   HAVING bool_and(i.leitura IS NOT NULL)""")
    return [(r[0], [l if isinstance(l, dict) else json.loads(l) for l in r[2]]) for r in cur.fetchall()]


def gravar_veredito(cur, ctrc, veredito, motivo):
    cur.execute("UPDATE comprov_cte SET veredito = %s, motivo = %s, conferido_em = NOW() WHERE ctrc = %s",
                (veredito, (motivo or '')[:300], ctrc))


def conferir_lidos(get_db, pacote, regs, grupos):
    """O veredito dos CT-e que já têm todas as imagens lidas e ainda estão sem veredito. Só código, sem chamar a
    IA (sem custo): roda no fim de cada rodada e ao subir o servidor (03/12/2026: a 1ª rodada foi parada no meio e
    as imagens lidas ficaram sem veredito). → {veredito: n}"""
    import comprovantes as cp
    out = {}
    conn = get_db()
    try:
        with conn.cursor() as cur:
            for ctrc, leituras in ctes_a_conferir(cur):
                e = pacote['ctes'].get(ctrc)
                if not e:                                # sem o CT-e no BI não há NF nem DACTE para comparar
                    continue
                exige = cp._exige_de(cp.chave_cliente(e.get('cnpj'), e.get('pag'), grupos), regs)
                if exige == 'nenhum':
                    continue
                v, mot = conferir(leituras, e, exige)
                gravar_veredito(cur, ctrc, v, mot)
                out[v] = out.get(v, 0) + 1
        conn.commit()
    finally:
        conn.close()
    return out


def rodar(get_db, pacote, regs, grupos, limite=40, client=None, log=print):
    """Lê até `limite` imagens novas dos saldos programados e dá o veredito dos CT-e que ficaram com todas as
    imagens lidas. Precisa de ANTHROPIC_API_KEY (ou outra credencial do SDK) só se houver imagem a ler. → resumo."""
    import comprovantes as cp
    conn = get_db()
    tot = {'imagens': 0, 'recusas': 0, 'erros': 0, 'entrada': 0, 'saida': 0, 'vereditos': {}}
    try:
        with conn.cursor() as cur:
            pendentes = imagens_a_ler(cur, limite, ctes_da_fila(pacote, regs, grupos))
        if pendentes and client is None:
            import anthropic
            client = anthropic.Anthropic()
        for sha, arq in pendentes:
            try:
                with open(os.path.join(cp.pasta_imagens(), arq), 'rb') as fh:
                    leitura = ler(client, fh.read())
            except Exception as e:                       # rede, arquivo sumido: tenta na próxima rodada
                tot['erros'] += 1
                log(f'comprovantes_ia: {sha[:10]}: {e.__class__.__name__}: {str(e)[:160]}')
                continue
            tot['imagens'] += 1
            tot['recusas'] += bool(leitura.get('_recusa'))
            tot['entrada'] += leitura['_uso']['entrada']
            tot['saida'] += leitura['_uso']['saida']
            with conn.cursor() as cur:
                gravar_leitura_ia(cur, sha, leitura)
            conn.commit()
    finally:
        conn.close()
    tot['vereditos'] = conferir_lidos(get_db, pacote, regs, grupos)
    tot['fim'] = datetime.now(timezone.utc).isoformat()
    return tot
