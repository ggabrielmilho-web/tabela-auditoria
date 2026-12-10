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

Leitura v2 (04/12/2026, validação de 73 casos à mão): a foto do SSW é pequena (~600×850) e o "0" borrado sai "3";
o cabeçalho do DACTE às vezes fica coberto pelos canhotos. O DACTE da transportadora traz mais duas identificações do
CT-e, que agora a IA também copia e o código confere — basta UMA bater:
  - a CHAVE DE ACESSO do CT-e (44 dígitos, modelo 57): o dígito verificador recusa a leitura errada;
  - o CÓDIGO DO SSW impresso no quadro do canto ("ABC 123456-7"), letra grande.
E mais: chave da NF transcrita com um dígito a mais é recuperada pela janela de 44 com DV certo; canhoto de NF com o
número ilegível conta como canhoto; o veredito novo `ok_ressalva` (provável, mas sem prova completa: "0 borrado" no
nº do DACTE, canhoto com nº ilegível) NÃO libera — vai para conferir à mão, como o divergente, até a diretoria
decidir. Leitura antiga (sem `_v`) de CT-e que não deu ok é relida (`imagens_a_ler`).

Leitura v3 (07/12/2026, regra 4 da diretoria — carga consolidada): no MANIFESTO (DAMDFE) a IA copia também o código
de cada CTRC da lista (`ctrcs_listados`), o nº do MDF-e e o "QTDE CT-e". O DAMDFE não traz o código do manifesto do
SSW (só o nº fiscal), então é a lista de CT-e que amarra a folha ao CTRB. Só as imagens já lidas como manifesto são
relidas (as outras ficam na v2: o pedido não mudou para elas).

Leitura v4 (07/12/2026, regra 6 da diretoria): o FORMULÁRIO de comprovante de entrega do próprio cliente (um por NF,
ex.: "Comprovante de Entrega — Dados de Transportes e Volumes Transportados") vai num campo separado
(`formularios_nf`), não mais misturado com o canhoto destacável da NF. Na regra `form_nf` só o formulário vale (um
para cada NF do CT-e, assinado ou carimbado); nas outras regras ele conta como canhoto, como antes. Só as imagens dos
CT-e de cliente `form_nf` são relidas; até a releitura, o veredito fica vazio (o CT-e aparece "processando").
"""
import base64
import io
import json
import os
import re
from datetime import datetime, timezone

MODELO = os.getenv('COMPROV_IA_MODELO', 'claude-sonnet-5-5')
ESFORCO = os.getenv('COMPROV_IA_ESFORCO', 'medium')          # o que os testes usaram (Sonnet + faixas: 10/10)
VERSAO = 7                                   # versão do pedido (gravada em `_v` de cada leitura)
VERSAO_V5 = 5                                # a v5 trouxe recibo de descarga/vale palete; a v6 (08/12) só reforça o canhoto
VERSAO_MANIFESTO = 3                         # a v3 mudou o manifesto; a v4, o formulário do cliente (form_nf)
VERSAO_FORM = 4                              # a v5 (08/12/2026): recibo de descarga, vale palete, recebimento eletrônico
RELER_TUDO_ABAIXO = 7                        # 08/12/2026: v6 (todo tipo de canhoto); 09/12: v7 (uma faixa de canhoto por item, nº
                                             # com dígitos deitados) — relê as fotos dos CT-e que não deram ok

PROMPT = """Você lê comprovantes de entrega de uma transportadora. A primeira imagem é o comprovante inteiro; as outras
são a MESMA imagem cortada em 3 faixas (topo, meio, base) e ampliada, para ler as letras pequenas e a escrita à mão.

O comprovante costuma ser o DACTE (documento auxiliar do CT-e) assinado/carimbado pelo recebedor, às vezes com o
canhoto da nota fiscal junto, às vezes só o canhoto da NF. Pode também ser outro papel (manifesto/DAMDFE, lista,
romaneio) — nesse caso diga qual em "documento" e NÃO preencha números de CT-e com números de outros documentos.
O canhoto da NF costuma vir de lado (o número da NF escrito na vertical, "NF-e Nº ... SÉRIE ...").

Transcreva SÓ o que está escrito. Não deduza nada. Campo de texto que não dá para ler: string vazia.
- ctes: o nº (e a série) do CT-e impresso no cabeçalho de CADA DACTE da imagem (pode haver mais de um) — não o nº do
  manifesto, da coleta nem da nota fiscal.
- chaves_cte: a chave de acesso de cada DACTE (44 dígitos, logo abaixo do código de barras do DACTE; às vezes vem
  formatada com pontos, barras e traços). Copie só os dígitos, na ordem, um por DACTE. Não confunda com a chave da
  NF-e (que fica no quadro de documentos/chaves NF-e).
- ctrcs_impressos: o código do conhecimento impresso no quadro do canto inferior direito do DACTE, acima de
  "FEC / nnn" (ex.: "ABC 123456-7"). Um por DACTE; se o DACTE não tiver esse quadro, lista vazia.
- nfs_documentos_originarios: as NFs citadas no DACTE (quadro "documentos originários" ou "chaves NF-e"); se só
  houver a chave de 44 dígitos, copie a chave inteira.
- canhotos_nf: TODO canhoto de NF que aparece na imagem (o canhoto destacável da nota, não o DACTE), com o nº de
  cada um; se o número não der para ler, numero = "" (o canhoto conta mesmo assim). Vale QUALQUER tipo de canhoto:
  o destacável assinado à mão; o canhoto ELETRÔNICO impresso pelo sistema do recebedor ("RECEBI(EMOS) DE …",
  conferente, matrícula, data de impressão, "NFe Nº"), inclusive na faixa embaixo do DACTE; o PROTOCOLO eletrônico de
  recebimento que lista as notas recebidas (um item por NF da lista); canhoto recortado em tiras, colado ou
  sobreposto ao DACTE, de lado ou de cabeça para baixo. Liste um item por canhoto. O nº é o do campo "NF-e Nº"
  (muitas vezes impresso na vertical, à direita): copie TODOS os dígitos, inclusive o primeiro — não use o nº de
  pedido, romaneio, carga ou protocolo que aparece no texto do canhoto.
  Cada faixa "RECEBEMOS DE … OS PRODUTOS CONSTANTES DA NOTA FISCAL ELETRÔNICA INDICADA AO LADO" colada, grampeada ou
  sobreposta ao DACTE É um canhoto: um item POR FAIXA, mesmo que várias sejam iguais (mesma data, assinatura e
  carimbo) e nenhuma tenha o nº legível — conte as faixas com cuidado. Às vezes o nº e a série vêm impressos com cada
  dígito DEITADO (girado 90°, parecendo letras ou sinais como "m", "w", "N", "Z", "E", "ơ", "-"): são dígitos —
  leia-os girando cada um; se ainda assim não der, numero = "".
- recibos_descarga: CADA recibo de carga/descarga da imagem (recibo de chapa, "Recibo Descarga Mercadoria", recibo de
  serviço de descarga, NFS-e de serviço de descarga/repaletização): as NFs que ele cita e o valor. Sem recibo, vazio.
- vales_palete: CADA "Vale Pallet"/vale palete da imagem: o nº do vale, a NF a que se refere ("NF-e ref.") e a
  quantidade de pallets. Sem vale, vazio.
- nfs_palete: o nº da NF de cada DANFE ou canhoto da imagem que seja de PALETE (natureza "remessa de vasilhame ou
  sacaria", produto palete/pallet). Sem isso, vazio.
- recebimento_eletronico: true quando o canhoto/comprovante foi IMPRESSO pelo sistema do recebedor com conferente,
  matrícula e data de recebimento (no lugar da assinatura à mão).
- formularios_nf: quando a imagem é um FORMULÁRIO próprio do cliente de comprovante de entrega (ex.: "Comprovante de
  Entrega — Dados de Transportes e Volumes Transportados", com os dados da NF-e, data de entrega, nome e carimbo do
  recebedor), o nº e a série da NF de cada formulário. Não ponha esse nº em canhotos_nf. Sem formulário, lista vazia.
- datas_escritas: as datas escritas à mão ou carimbadas (chegada, saída, recebimento).
- Só no MANIFESTO (DAMDFE); em qualquer outro documento deixe vazio:
  - ctrcs_listados: o código de CADA linha da coluna "CTRC" da tabela do manifesto (ex.: "ABC 123456-7"), na ordem,
    todos os da folha;
  - manifesto_numero: o "NÚMERO" do DAMDFE (com a série, ex.: "002 000012345");
  - manifesto_qtd_ctes: o "QTDE CT-e" do cabeçalho."""

ESQUEMA = {
    'type': 'object',
    'properties': {
        'documento': {'type': 'string', 'enum': ['DACTE', 'canhoto NF', 'DACTE + canhoto NF', 'manifesto', 'outro']},
        'ctes': {'type': 'array', 'items': {
            'type': 'object', 'properties': {'serie': {'type': 'string'}, 'numero': {'type': 'string'}},
            'required': ['serie', 'numero'], 'additionalProperties': False}},
        'chaves_cte': {'type': 'array', 'items': {'type': 'string'}},
        'ctrcs_impressos': {'type': 'array', 'items': {'type': 'string'}},
        'nfs_documentos_originarios': {'type': 'array', 'items': {'type': 'string'}},
        'canhotos_nf': {'type': 'array', 'items': {
            'type': 'object', 'properties': {'serie': {'type': 'string'}, 'numero': {'type': 'string'}},
            'required': ['serie', 'numero'], 'additionalProperties': False}},
        'formularios_nf': {'type': 'array', 'items': {
            'type': 'object', 'properties': {'serie': {'type': 'string'}, 'numero': {'type': 'string'}},
            'required': ['serie', 'numero'], 'additionalProperties': False}},
        'recibos_descarga': {'type': 'array', 'items': {
            'type': 'object', 'properties': {'nfs': {'type': 'array', 'items': {'type': 'string'}}, 'valor': {'type': 'string'}},
            'required': ['nfs', 'valor'], 'additionalProperties': False}},
        'vales_palete': {'type': 'array', 'items': {
            'type': 'object', 'properties': {'numero': {'type': 'string'}, 'nf_ref': {'type': 'string'},
                                             'quantidade': {'type': 'string'}},
            'required': ['numero', 'nf_ref', 'quantidade'], 'additionalProperties': False}},
        'nfs_palete': {'type': 'array', 'items': {'type': 'string'}},
        'recebimento_eletronico': {'type': 'boolean'},
        'tem_assinatura': {'type': 'boolean'},
        'tem_carimbo': {'type': 'boolean'},
        'nome_recebedor': {'type': 'string'},
        'datas_escritas': {'type': 'array', 'items': {'type': 'string'}},
        'legivel': {'type': 'boolean'},
        'observacao': {'type': 'string'},
        'ctrcs_listados': {'type': 'array', 'items': {'type': 'string'}},
        'manifesto_numero': {'type': 'string'},
        'manifesto_qtd_ctes': {'type': 'string'},
    },
    'required': ['documento', 'ctes', 'chaves_cte', 'ctrcs_impressos', 'nfs_documentos_originarios', 'canhotos_nf', 'tem_assinatura', 'tem_carimbo',
                 'nome_recebedor', 'datas_escritas', 'legivel', 'observacao', 'ctrcs_listados', 'manifesto_numero',
                 'manifesto_qtd_ctes', 'formularios_nf', 'recibos_descarga', 'vales_palete', 'nfs_palete',
                 'recebimento_eletronico'],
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
    d['_v'] = VERSAO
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


def dv_ok(d):
    """O dígito verificador (módulo 11, pesos 2–9 da direita) da chave de 44 dígitos de CT-e/NF-e."""
    if len(d) != 44 or not d.isdigit():
        return False
    r = sum(int(c) * p for c, p in zip(reversed(d[:43]), [2, 3, 4, 5, 6, 7, 8, 9] * 6)) % 11
    return int(d[43]) == (0 if r < 2 else 11 - r)


def nct_da_chave(s):
    """Nº do CT-e pela chave de acesso — só chave de CT-e (modelo 57) com o DV certo; senão None."""
    d = re.sub(r'\D', '', str(s or ''))
    return str(int(d[25:34])) if dv_ok(d) and d[20:22] == '57' else None


def codigo_ctrc(s):
    """O código do CT-e no SSW só com letras e dígitos: 'ABC 123456-7' → 'ABC1234567'."""
    return re.sub(r'[^A-Z0-9]', '', str(s or '').upper())


def nfs_citadas(xs):
    """As NFs citadas no DACTE. Chave de 44 → nº; com dígito(s) a mais, a janela de 44 com o DV certo; nº curto
    (até 9 dígitos) → ele mesmo. Sequência que não é nada disso fica de fora (não inventa NF para cobrar canhoto)."""
    out = set()
    for x in xs or []:
        d = re.sub(r'\D', '', str(x or ''))
        if not d:
            continue
        if len(d) <= 9:
            out.add(str(int(d)))
        elif len(d) == 44:
            out.add(str(int(d[25:34])))
        elif len(d) > 44:
            for i in range(len(d) - 43):
                if dv_ok(d[i:i + 44]):
                    out.add(str(int(d[i + 25:i + 34])))
                    break
    return out


def _zero_borrado(lido, certo):
    """O nº lido difere do certo só por '0' lido como '3' (cópia borrada do SSW: 000.000.314 → 000.003.314)."""
    a, b = lido.zfill(9), certo.zfill(9)
    return len(a) == len(b) == 9 and a != b and all(x == y or (x == '3' and y == '0') for x, y in zip(a, b))


def _um_digito(a, b):
    return len(a) == len(b) and sum(x != y for x, y in zip(a, b)) == 1


def _digito_a_menos(curto, longo):
    """08/12/2026: o nº lido perdeu UM dígito do nº certo (ex.: 0123456 lido 23456; 0654321 lido 65321)."""
    return len(longo) == len(curto) + 1 and any(longo[:i] + longo[i + 1:] == curto for i in range(len(longo)))


DOCS = ('DACTE', 'canhoto NF', 'DACTE + canhoto NF')


def _tem_o_dacte(l, num, codigo):
    """Esta leitura (uma imagem) mostra o DACTE deste CT-e — pelo nº do cabeçalho, pela chave ou pelo código SSW?"""
    return ((bool(num) and (num in {nf_de(x.get('numero')) for x in (l.get('ctes') or [])}
                            or num in {nct_da_chave(x) for x in (l.get('chaves_cte') or [])}))
            or (bool(codigo) and codigo in {codigo_ctrc(x) for x in (l.get('ctrcs_impressos') or [])}))


def _dacte_do_contratante(l, cnpj_tomador, nfs, canh_n):
    """08/12/2026 (usuário): SUBCONTRATO — o DACTE que volta assinado é o do CT-e do contratante (o tomador que
    subcontratou a Rizza; o nº dele vem destacado nas chaves do DACTE da Rizza), e os canhotos são das mesmas NFs.
    Vale se a chave lida for de CT-e (modelo 57, DV certo) emitido pelo CNPJ do tomador E a foto estiver amarrada a
    esta carga: o DACTE lista uma NF deste CT-e ou veio canhoto de uma NF dele. → nº do CT-e do contratante ou None."""
    tom = re.sub(r'\D', '', str(cnpj_tomador or ''))
    if len(tom) != 14 or not nfs:
        return None
    if not (nfs_citadas(l.get('nfs_documentos_originarios') or []) & nfs or canh_n & nfs):
        return None
    cab = {nf_de(x.get('numero')) for x in (l.get('ctes') or [])} - {None}
    for x in l.get('chaves_cte') or []:
        d = re.sub(r'\D', '', str(x or ''))
        if len(d) != 44 or d[20:22] != '57' or d[6:20] != tom:
            continue
        n = str(int(d[25:34]))
        # 08/12/2026: a IA pode errar um dígito no fim da chave (o código e o DV) — num caso real veio "...11 0529 2800"
        # lido "...11 1052 9280". Com o CNPJ do tomador exato, vale se o nº dentro da chave = o do cabeçalho da mesma foto
        if dv_ok(d) or n in cab:
            return n
    return None


def conferir(leituras, cte, exige):
    """A conferência do CT-e: a base (`_conferir_base`: DACTE, canhotos, formulário) e, se deu ok, o que a planilha
    COMPROVANTES pede a mais (08/12/2026): o canhoto (ou vale) da NF de palete citada na observação do CT-e
    (`palete`/`nf_palete`) e o recibo de descarga quando houve descarga paga (`descarga`)."""
    v, mot = _conferir_base(leituras, cte, exige)
    if v != 'ok':
        return v, mot
    ls = [l for l in leituras if l and not l.get('_recusa') and not l.get('_erro')]
    pal, nfp = cte.get('palete'), nf_de(cte.get('nf_palete'))
    if pal and nfp and exige != 'cte':     # só o CT-e (destino próprio, Só DACTE): o canhoto de palete não é cobrado
        canh = {nf_de(x.get('numero')) for l in ls for x in (l.get('canhotos_nf') or []) + (l.get('formularios_nf') or [])}
        vale = any(l.get('vales_palete') for l in ls) and pal in PALETE_COM_VALE
        a_mais = _canhoto_a_mais(ls, cte, nfp) if pal == PALETE_CONTAGEM and nfp not in canh and not vale else None
        if nfp not in canh and not vale and not a_mais:
            return 'canhoto_pendente', (f"falta o canhoto da NF de palete {nfp}" + (' (ou o vale palete)' if pal in PALETE_COM_VALE else '')
                                        + f" — {mot}")
        mot += (f" + {'canhoto' if nfp in canh else 'vale'} da NF de palete {nfp}" if not a_mais else
                f" + {a_mais[0]} canhotos" + (f" em {a_mais[2]} fotos (contados juntos pela IA, sem repetir folha)" if a_mais[2] else '')
                + f" para {a_mais[1]} NF{'s' if a_mais[1] > 1 else ''} do CT-e: o a mais é o da NF de palete {nfp} (nº não legível)")
    if cte.get('descarga'):
        if not any(l.get('recibos_descarga') for l in ls):
            brl = f"{float(cte['descarga']):,.2f}".replace(',', 'X').replace('.', ',').replace('X', '.')
            return 'canhoto_pendente', f"falta o recibo de descarga (descarga paga R$ {brl}) — {mot}"
        mot += ' + recibo de descarga'
    return 'ok', mot


# A opção de palete do cliente (comprovantes.PALETE) que aceita o vale e a que aceita "1 canhoto a mais" (09/12/2026,
# Nestlé: a folha traz o DACTE e um canhoto por NF + o do palete, todos sem o nº legível — "veio um canhoto a mais")
PALETE_CONTAGEM = 'canhoto_vale_ou_contagem'
PALETE_COM_VALE = ('canhoto_ou_vale', PALETE_CONTAGEM)


def _contagem_por_foto(ls, nfs):
    """(canhotos com o nº de uma NF de `nfs`, sem repetir; [canhotos sem nº legível de cada foto])."""
    itens = [[x for x in (l.get('canhotos_nf') or []) + (l.get('formularios_nf') or [])] for l in ls]
    com_n = {nf_de(x.get('numero')) for it in itens for x in it} & set(nfs)
    return com_n, [sum(1 for x in it if not str(x.get('numero') or '').strip()) for it in itens]


def _canhoto_a_mais(ls, cte, nfp):
    """O canhoto da NF de palete pela contagem: (canhotos, NFs do CT-e, fotos somadas) se as fotos têm ao menos um
    canhoto a mais que as NFs do CT-e (lista do XML), ou None. Conta os canhotos com o nº de uma NF deste CT-e (sem
    repetir) + os sem nº legível da foto que tem mais deles — não soma fotos: duas digitalizações da mesma folha
    contariam em dobro. Com a CONTAGEM CONJUNTA (09/12/2026: a IA olhou todas as fotos juntas e contou os canhotos
    distintos, sem repetir folha), soma as fotos, limitado ao que ela contou. Canhoto com o nº de outra NF não conta."""
    nfs = set(cte.get('nfs_xml') or ()) - {nfp}
    if not nfs:
        return None
    com_n, por_foto = _contagem_por_foto(ls, nfs)
    sem_n = max(por_foto, default=0)
    total, fotos = len(com_n) + sem_n, 0
    cont = cte.get('contagem') or {}
    if isinstance(cont.get('canhotos_distintos'), int) and sum(1 for n in por_foto if n) >= 2:
        junto = min(len(com_n) + sum(por_foto), cont['canhotos_distintos'])
        if junto > total:
            total, fotos = junto, sum(1 for n in por_foto if n)
    return (total, len(nfs), fotos) if sem_n and total >= len(nfs) + 1 else None


def _conferir_base(leituras, cte, exige):
    """As leituras de todas as imagens do CT-e × o CT-e do sistema (`cte`: nf, num do DACTE, cte = código do SSW).
    → (veredito, motivo): ok · ok_ressalva · canhoto_pendente · divergente · ilegivel.
    `exige`: nf_cte (canhoto da NF + DACTE), nf (só o canhoto), cte (só o DACTE deste CT-e, assinado/carimbado — o
    canhoto não é cobrado), form_nf (o formulário de entrega do cliente, um por NF; canhoto e DACTE não valem) ou
    nf_ou_cte (o DACTE assinado OU os canhotos). `local_palete` devolve/fica_vale: aceita UMA NF a menos (a de palete,
    cujo comprovante fica no físico). `ok_ressalva` não libera: conferir à mão."""
    ls = [l for l in leituras if l and not l.get('_recusa') and not l.get('_erro')]
    if not ls:
        return 'ilegivel', 'a IA não leu nenhuma imagem deste CT-e — conferir à mão'
    if not any(l.get('legivel') for l in ls):
        return 'ilegivel', 'imagem ilegível — conferir à mão'
    docs = {l.get('documento') for l in ls}
    if exige == 'form_nf':
        return _conferir_formulario(ls, cte)
    # 07/12/2026 (v4): fora da regra form_nf, o formulário do cliente conta como canhoto (como antes da v4)
    ls = [{**l, 'canhotos_nf': (l.get('canhotos_nf') or []) + (l.get('formularios_nf') or [])} if l.get('formularios_nf')
          else l for l in ls]
    # manifesto nunca vale (ele lista as chaves e os códigos dos CT-e); "outro" só se tiver canhoto de NF
    validos = [l for l in ls if l.get('documento') in DOCS or (l.get('documento') == 'outro' and l.get('canhotos_nf'))]
    if not validos:
        return 'divergente', f"a imagem não é DACTE nem canhoto de NF ({', '.join(sorted(d or '?' for d in docs))})"
    com_dacte = [l for l in validos if 'DACTE' in (l.get('documento') or '') or l.get('chaves_cte')
                 or l.get('ctrcs_impressos')]
    nf, num, codigo = nf_de(cte.get('nf')), nf_de(cte.get('num')), codigo_ctrc(cte.get('cte'))
    cab = {nf_de(x.get('numero')) for l in com_dacte for x in (l.get('ctes') or [])} - {None}
    chv = {nct_da_chave(x) for l in com_dacte for x in (l.get('chaves_cte') or [])} - {None}
    cod = {codigo_ctrc(x) for l in com_dacte for x in (l.get('ctrcs_impressos') or [])} - {''}
    por = [n for n, ok in (('cabeçalho', bool(num) and num in cab), ('chave', bool(num) and num in chv),
                           ('código SSW', bool(codigo) and codigo in cod)) if ok]
    dacte_ok = bool(por)
    via = '' if not por or 'cabeçalho' in por else f" (pel{'a' if por[0] == 'chave' else 'o'} {por[0]})"
    dacte_txt = f"DACTE {num}{via}" if dacte_ok else ''
    sub = {}
    if not dacte_ok and cte.get('nfs_xml'):         # 08/12/2026: subcontrato — o DACTE do contratante (o tomador)
        _cn = {nf_de(x.get('numero')) for l in validos for x in (l.get('canhotos_nf') or [])} - {None}
        for l in com_dacte:
            n_sub = _dacte_do_contratante(l, cte.get('cnpj'), set(cte['nfs_xml']), _cn)
            if n_sub:
                sub[id(l)] = n_sub
        if sub:
            dacte_ok, por = True, ['subcontrato']
            dacte_txt = f"DACTE {', '.join(sorted(set(sub.values())))} do contratante (subcontrato)"

    def eh_o_dacte(l):
        return _tem_o_dacte(l, num, codigo) or id(l) in sub
    if exige == 'nf_ou_cte':        # 08/12/2026: o DACTE assinado basta; sem ele, valem os canhotos (regra "Só NF")
        if dacte_ok and any((l.get('tem_assinatura') or l.get('tem_carimbo') or l.get('recebimento_eletronico'))
                            and eh_o_dacte(l) for l in com_dacte):
            return 'ok', f"{dacte_txt} assinado/carimbado (o cliente aceita o DACTE ou os canhotos)"
        exige = 'nf'
    outro = bool(chv or cod) and not dacte_ok            # chave/código legíveis, e de outro CT-e
    canh = [str(x.get('numero') or '') for l in validos for x in (l.get('canhotos_nf') or [])]
    canh_n = {nf_de(x) for x in canh} - {None}
    # 08/12/2026 (tolerância baixa, aprovada): canhoto lido com UM dígito a menos vale pela NF do XML se casar com UMA só
    # NF deste CT-e que ainda não tem canhoto (e não for a NF de palete lida certa)
    lido_menos = []
    if cte.get('nfs_xml'):
        palete = nf_de(cte.get('nf_palete'))
        for c in sorted(canh_n - set(cte['nfs_xml'])):
            if c == palete:
                continue
            cands = [n for n in set(cte['nfs_xml']) - canh_n if _digito_a_menos(c, n)]
            if len(cands) == 1:
                canh_n = (canh_n - {c}) | {cands[0]}
                lido_menos.append(f"{cands[0]} (lido {c})")
    canh_sem = sum(1 for x in canh if not nf_de(x))
    # 07/12/2026: a lista do XML do CT-e (`nfs_xml`, todas as NFs) manda; sem ela, a NF do BI + as que a IA leu no
    # DACTE (o BI traz uma só e o DACTE pode cortar a lista)
    xml = cte.get('nfs_xml')
    if xml:
        nfs = set(xml)
    else:
        nfs = (nfs_citadas([x for l in com_dacte for x in (l.get('nfs_documentos_originarios') or [])]) | {nf}) - {None}
    # 08/12/2026: o recebimento eletrônico (impresso pelo recebedor com conferente/matrícula) vale no lugar da assinatura
    if not any(l.get('tem_assinatura') or l.get('tem_carimbo') or l.get('recebimento_eletronico') for l in validos):
        return 'divergente', 'sem assinatura nem carimbo'
    ressalva = None
    # 08/12/2026 (aprovado): folha com 2 CT-e — o cliente junta o DACTE de OUTRO CT-e com os canhotos de vários. Na regra
    # Só NF, se o canhoto de uma NF deste CT-e está na foto, o DACTE do outro não trava (o canhoto é a prova)
    if outro and exige == 'nf' and canh_n & nfs:
        outro = False
    if not dacte_ok and (exige in ('nf_cte', 'cte') or outro):
        quase = sorted(x for x in cab if num and _zero_borrado(x, num))
        if exige in ('nf_cte', 'cte') and quase and nf in canh_n and not outro:
            # só com o canhoto da NF deste CT-e na mesma foto, lido exato: é ele que amarra a foto à carga certa
            ressalva = f"DACTE lido {quase[0]} ≈ {num} (cópia borrada: 0 lido como 3)"
        elif outro:
            return 'divergente', f"o DACTE da imagem é de outro CT-e ({', '.join(sorted(cod or chv))}), não o {codigo or num}"
        elif cab and num:
            return 'divergente', f"o DACTE da imagem é o {', '.join(sorted(cab))}, não o {num}"
        elif not com_dacte:
            return 'divergente', 'falta o DACTE (só veio o canhoto da NF)'
        else:
            return 'divergente', ('o nº do DACTE não aparece na imagem' if not num else
                                  f"o nº do DACTE {num} não aparece na imagem")
    if exige == 'cte':
        # 07/12/2026 (diretoria, Nestlé): basta o DACTE deste CT-e assinado/carimbado — e é NELE que tem de estar a
        # assinatura ou o carimbo (não num canhoto ou outro papel da mesma folha)
        if ressalva:
            return 'ok_ressalva', f"{ressalva} + canhoto da NF {nf} — conferir à mão"
        if not any((l.get('tem_assinatura') or l.get('tem_carimbo')) and eh_o_dacte(l) for l in com_dacte):
            return 'divergente', f"{dacte_txt} sem assinatura nem carimbo"
        return 'ok', f"{dacte_txt} assinado/carimbado (o cliente aceita só o DACTE)"
    bate = canh_n & nfs
    # 08/12/2026 (aprovado): a mensagem diz o motivo real
    palete = ({nf_de(cte.get('nf_palete'))} | nfs_citadas([x for l in validos for x in (l.get('nfs_palete') or [])])) - {None}
    if canh_n and not bate and not canh_sem and canh_n <= palete:
        return 'canhoto_pendente', (f"veio só o canhoto da NF de palete {', '.join(sorted(canh_n))}; falta o da NF "
                                    f"{', '.join(sorted(nfs))}")
    if canh_n and not bate and not canh_sem:
        cortado = sorted({c for c in canh_n for n in nfs if 4 <= len(c) < len(n) and n.startswith(c)})
        if cortado:
            return 'divergente', (f"canhoto com o nº cortado na foto (lido {', '.join(cortado)}; as NFs do CT-e são "
                                  f"{', '.join(sorted(nfs))}) — conferir à mão")
        perto = sorted({c for c in canh_n for n in nfs if _um_digito(c, n)})
        if perto:
            return 'divergente', (f"o canhoto da NF {', '.join(perto)} difere 1 dígito da NF do CT-e "
                                  f"({', '.join(sorted(nfs))}) — provável erro de leitura, conferir à mão")
        return 'divergente', (f"o canhoto é da NF {', '.join(sorted(canh_n))}, que não é deste CT-e "
                              f"(NF {', '.join(sorted(nfs))})")
    if not canh_n and not canh_sem:
        if ressalva:                         # sem canhoto não há o que amarre a leitura borrada
            return 'divergente', f"o nº do DACTE {num} não aparece na imagem"
        return 'canhoto_pendente', (f"{dacte_txt} carimbado/assinado, sem canhoto da NF" if dacte_ok
                                    else 'sem canhoto da NF')
    falta = nfs - canh_n
    nota = f"; canhoto lido com um dígito a menos: {', '.join(lido_menos)}" if lido_menos else ''
    lp = cte.get('local_palete')
    if falta and lp in ('devolve', 'fica_vale') and len(falta) == 1 and len(nfs) >= 2 and not canh_sem:
        nota = (f"; NF {next(iter(falta))} sem canhoto dispensada (local "
                f"{'devolve os pallets no ato' if lp == 'devolve' else 'emite vale palete'})")
        falta = set()
    if falta and canh_sem >= len(falta):
        partes = ([ressalva] if ressalva else ([dacte_txt] if dacte_txt else [])) + \
                 ([f"canhoto da NF {', '.join(sorted(bate))}"] if bate else []) + \
                 [f"{canh_sem} canhoto{'s' if canh_sem > 1 else ''} com o nº ilegível"]
        return 'ok_ressalva', ' + '.join(partes) + ' — conferir à mão'
    if falta:
        pal_f = falta & palete
        return 'canhoto_pendente', (f"canhoto da NF {', '.join(sorted(bate))}; falta o da NF "
                                    + (f"de palete {', '.join(sorted(pal_f))}" if pal_f == falta else f"{', '.join(sorted(falta))}"))
    if ressalva:
        return 'ok_ressalva', f"{ressalva} + canhoto da NF {', '.join(sorted(bate))} — conferir à mão"
    if xml is None and not dacte_ok:
        # só canhoto, sem DACTE e sem a lista do XML: a NF do BI é UMA — o CT-e pode ter outras sem canhoto
        return 'ok_ressalva', f"canhoto da NF {', '.join(sorted(bate))}; {_sem_lista(cte)} — conferir à mão"
    return 'ok', (f"{dacte_txt} + canhoto da NF {', '.join(sorted(bate))}" if exige == 'nf_cte' and dacte_ok
                  else f"canhoto da NF {', '.join(sorted(bate))}") + nota


def _conferir_formulario(ls, cte):
    """Regra form_nf (07/12/2026, regra 6 da diretoria): um formulário de entrega do cliente para CADA NF do CT-e
    (lista do XML), assinado ou carimbado. Canhoto comum e DACTE não valem."""
    xml = cte.get('nfs_xml')
    nfs = set(xml) if xml else ({nf_de(cte.get('nf'))} - {None})
    form = {}                                       # nº da NF → o formulário dela está assinado/carimbado?
    for l in ls:
        ass = bool(l.get('tem_assinatura') or l.get('tem_carimbo'))
        for x in l.get('formularios_nf') or []:
            n = nf_de(x.get('numero'))
            if n:
                form[n] = form.get(n, False) or ass
    if not form:
        outros = [d for l in ls for d in (['canhoto'] if l.get('canhotos_nf') else []) + (['DACTE'] if l.get('ctes') else [])]
        return 'divergente', ('falta o formulário de entrega do cliente (um por NF) — ' +
                              (f"{' e '.join(sorted(set(outros)))} sozinho não vale para este cliente" if outros
                               else 'a imagem não é o formulário'))
    ok = {n for n, a in form.items() if a and n in nfs}
    if not ok and not (set(form) & nfs):
        perto = sorted({f for f in form for n in nfs if _um_digito(f, n)})
        if perto:
            return 'divergente', (f"o formulário da NF {', '.join(perto)} difere 1 dígito da NF do CT-e "
                                  f"({', '.join(sorted(nfs))}) — provável erro de leitura, conferir à mão")
        return 'divergente', (f"o formulário é da NF {', '.join(sorted(form))}, que não é deste CT-e "
                              f"(NF {', '.join(sorted(nfs))})")
    sem_ass = sorted(n for n, a in form.items() if not a and n in nfs)
    falta = nfs - ok
    if sem_ass and set(sem_ass) >= falta:
        return 'divergente', f"formulário da NF {', '.join(sem_ass)} sem assinatura nem carimbo"
    if falta:
        return 'canhoto_pendente', (f"formulário da NF {', '.join(sorted(ok)) or '—'}; falta o formulário da NF "
                                    f"{', '.join(sorted(falta))}")
    if xml is None:
        return 'ok_ressalva', f"formulário da NF {', '.join(sorted(ok))}; {_sem_lista(cte)} — conferir à mão"
    return 'ok', f"formulário de entrega da NF {', '.join(sorted(ok))}"


# ── banco ────────────────────────────────────────────────────────────────────────────────────────────
def imagens_a_ler(cur, limite, ctrcs, reler_form=()):
    # 08/12/2026: `reler_form` = os CT-e cujas imagens se releem na versão atual (form_nf e os da v5: palete, local
    # de descarga, descarga paga)
    """As imagens a ler dos CT-e em `ctrcs` (os dos saldos programados): as não lidas e, depois, as lidas por um
    pedido mais antigo (`_v` < RELER_TUDO_ABAIXO; manifesto: < VERSAO) de CT-e que ainda não deu ok. Foto de saldo que já foi pago não é lida: não
    serve para nada (03/12/2026 — a 1ª rodada leu o acumulado desde 17/11)."""
    if not ctrcs:
        return []
    # `reler_form`: CT-e de cliente form_nf — as imagens deles são relidas na v4 (o formulário ganhou campo próprio),
    # mesmo as de CT-e que já deram ok pela regra antiga
    cur.execute("""SELECT i.sha256, i.arquivo FROM comprov_imagem i
                    WHERE (i.sha256 IN (SELECT unnest(imagens) FROM comprov_cte
                                         WHERE ctrc = ANY(%s) AND (veredito IS NULL OR veredito <> 'ok'))
                           AND (i.leitura IS NULL OR COALESCE(i.leitura->>'_v', '1')::int < %s
                                OR (i.leitura->>'documento' = 'manifesto' AND COALESCE(i.leitura->>'_v', '1')::int < %s)))
                       OR (i.sha256 IN (SELECT unnest(imagens) FROM comprov_cte WHERE ctrc = ANY(%s))
                           AND COALESCE(i.leitura->>'_v', '1')::int < %s)
                    ORDER BY (i.leitura IS NOT NULL), i.recebida_em LIMIT %s""",
                (sorted(ctrcs), RELER_TUDO_ABAIXO, VERSAO_MANIFESTO, sorted(set(reler_form) & set(ctrcs)), VERSAO_V5, limite))
    return cur.fetchall()


def ctes_da_fila(pacote, regs, grupos, so_exige=None, so=None):
    """Os CT-e (sem pontuação) que pedem comprovante a algum saldo programado — o que vale a pena a IA ler.
    `so_exige`: só os de cliente com essa regra; `so(e, regra_do_cliente)`: só os que passam no filtro."""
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
            ex = cp.exige_do_cte(e, regs, grupos)
            if ex == 'nenhum' or (so_exige and ex != so_exige):
                continue
            if so and not so(e, regs.get(cp.chave_cliente(e.get('cnpj'), e.get('pag'), grupos)) or {}):
                continue
            out.add(cp._doc(e.get('cte') or ce))
    return out


def gravar_veredito(cur, ctrc, veredito, motivo):
    # 07/12/2026: tinha sumido no commit da leitura v2 (966e658) — conferir_lidos caía em NameError ao mudar um veredito
    cur.execute("UPDATE comprov_cte SET veredito = %s, motivo = %s, conferido_em = NOW() WHERE ctrc = %s",
                (veredito, (motivo or '')[:300], ctrc))


def gravar_leitura_ia(cur, sha, leitura):
    cur.execute("UPDATE comprov_imagem SET leitura = %s, modelo = %s, lida_em = NOW() WHERE sha256 = %s",
                (json.dumps(leitura, ensure_ascii=False), leitura.get('_modelo'), sha))


def _sem_lista(cte):
    """10/12/2026: por que não há a lista de NFs do XML — ainda não lida, ou o SSW não tem XML deste documento."""
    if cte.get('sem_xml'):
        return 'documento sem XML no SSW (série de serviço): a lista de NFs não existe'
    return 'a lista de NFs do CT-e ainda não foi lida (XML)'


def ctes_a_conferir(cur, ctrcs=None):
    """CT-e com comprovante cujas imagens já foram todas lidas pela IA, com o veredito atual e a lista de NFs do XML.
    Todos, não só os sem veredito: a comparação é código, e quando ela melhora o veredito de quem já foi lido muda
    junto. `ctrcs`: só esses (a lista de NFs de um CT-e acabou de chegar)."""
    cur.execute("""SELECT c.ctrc, c.veredito, c.motivo, array_agg(i.leitura) AS leituras, c.nfs, c.imagens, c.contagem,
                          c.sem_xml
                     FROM comprov_cte c JOIN comprov_imagem i ON i.sha256 = ANY(c.imagens)
                    WHERE cardinality(c.imagens) > 0""" +      # 08/12/2026: foto de ocorrência também (sem o link)
                ("" if ctrcs is None else " AND c.ctrc = ANY(%s)") + """
                    GROUP BY c.ctrc, c.veredito, c.motivo, c.nfs, c.imagens, c.contagem, c.sem_xml
                   HAVING bool_and(i.leitura IS NOT NULL)""", () if ctrcs is None else (sorted(ctrcs),))
    return [(r[0], r[1], r[2], [l if isinstance(l, dict) else json.loads(l) for l in r[3]],
             r[4] if r[4] is None or isinstance(r[4], list) else json.loads(r[4]), contagem_em_vigor(r[6], r[5]),
             bool(r[7]) if len(r) > 7 else False)
            for r in cur.fetchall()]


def contagem_em_vigor(cont, imagens):
    """A contagem conjunta gravada, se foi feita com estas mesmas fotos e nesta versão (foto nova = conta de novo)."""
    if isinstance(cont, str):
        cont = json.loads(cont)
    if not cont or cont.get('v') != VERSAO_CONTAGEM or sorted(cont.get('imagens') or []) != sorted(imagens or []):
        return None
    return cont


def precisa_v5(e, r):
    """08/12/2026: o CT-e depende do que só a leitura v5 traz (vale palete, recibo de descarga, recebimento eletrônico)."""
    return (r.get('palete') or 'nao') != 'nao' or bool(r.get('palete_local')) or bool(e.get('descarga'))


def conferir_cur(cur, pacote, regs, grupos, ctrcs=None):
    """O veredito dos CT-e com todas as imagens lidas (ou só de `ctrcs`) — grava só o que mudou. → {veredito: n}"""
    import comprovantes as cp
    out = {}
    cur.execute("SELECT to_regclass('comprov_palete_local')")       # a tabela nasce no 1º acesso do painel
    r = cur.fetchone()
    locais = cp.palete_locais(cur) if r and r[0] else {}
    for ctrc, v_atual, mot_atual, leituras, nfs, cont, sem_xml in ctes_a_conferir(cur, ctrcs):
        e = pacote['ctes'].get(ctrc)
        if not e:                                    # sem o CT-e no BI não há NF nem DACTE para comparar
            continue
        exige = cp.exige_do_cte(e, regs, grupos)
        if exige == 'nenhum':
            continue
        ctx = cp.contexto_conferencia(e, regs, grupos, locais)
        velhas = any(int(l.get('_v') or 1) < VERSAO_V5 for l in leituras if l and not l.get('_recusa'))
        if velhas and (ctx['descarga'] or ctx['palete'] in PALETE_COM_VALE):
            # 08/12/2026: a leitura de antes da v5 não traz o recibo de descarga nem o vale palete — sem veredito até
            # a releitura (aparece "processando")
            v, mot = None, 'aguardando a releitura da IA (palete/recibo de descarga)'
        elif exige == 'form_nf' and any(int(l.get('_v') or 1) < VERSAO_FORM for l in leituras if l and not l.get('_recusa')):
            # leitura de antes do campo do formulário: sem veredito até a releitura (aparece "processando") — a leitura
            # antiga misturava formulário e canhoto e poderia liberar com um canhoto comum
            v, mot = None, 'aguardando a releitura da IA (formulário por NF)'
        else:
            v, mot = conferir(leituras, {**e, **ctx, 'nfs_xml': cp.nfs_canhoto(nfs) if nfs is not None else None,
                                         'contagem': cont, 'sem_xml': sem_xml}, exige)
        if (v, (mot or '')[:300]) != (v_atual, mot_atual):
            gravar_veredito(cur, ctrc, v, mot)
            out[v] = out.get(v, 0) + 1
    return out


# ── a contagem conjunta (09/12/2026) ──────────────────────────────────────────────────────────────────
# A IA lê uma foto por vez e não sabe se duas fotos são a mesma folha. Quando o canhoto do palete só fecha somando os
# canhotos de várias fotos (opção de palete "1 canhoto a mais"), ela recebe as fotos com canhoto JUNTAS numa chamada e
# conta os canhotos distintos, apontando as fotos que repetem folha. Uma vez por conjunto de fotos (foto nova = de novo).
VERSAO_CONTAGEM = 1
MAX_FOTOS_CONTAGEM = 8                          # mais que isso numa chamada pesa demais: fica para a conferência à mão
LIMITE_CONTAGEM = 20                            # CT-e por rodada

PROMPT_CONTAGEM = """As {n} imagens acima são comprovantes de entrega anexados ao MESMO conhecimento de transporte (fotos ou
digitalizações). Lendo cada imagem sozinha, foram contados estes canhotos de nota fiscal: {por}.

Responda olhando as imagens JUNTAS:
- repeticoes: cada caso em que uma imagem mostra a MESMA folha de papel (inteira ou um pedaço) que outra — a mesma
  folha digitalizada ou fotografada de novo, ou um close de um trecho que já aparece em outra imagem. Compare o
  conteúdo: datas e horas escritas, assinaturas, carimbos, a posição e a ordem das faixas de canhoto, dobras, manchas,
  cortes e grampos. Folhas DIFERENTES com canhotos parecidos (mesma data, mesma assinatura, mesmo carimbo — comum numa
  entrega com muitas notas) NÃO são repetição. Sem repetição, lista vazia.
- canhotos_por_imagem: quantos canhotos de nota fiscal há em cada imagem, na ordem (cada faixa "RECEBEMOS DE … OS
  PRODUTOS CONSTANTES DA NOTA FISCAL" colada, grampeada ou sobreposta conta como um canhoto).
- canhotos_distintos: quantos canhotos DIFERENTES há somando todas as imagens, contando uma vez só o canhoto que
  aparece em mais de uma imagem.
- observacao: uma frase com o que você viu."""

ESQUEMA_CONTAGEM = {
    'type': 'object',
    'properties': {
        'repeticoes': {'type': 'array', 'items': {
            'type': 'object', 'properties': {'imagem': {'type': 'integer'}, 'repete': {'type': 'integer'},
                                             'o_que': {'type': 'string'}},
            'required': ['imagem', 'repete', 'o_que'], 'additionalProperties': False}},
        'canhotos_por_imagem': {'type': 'array', 'items': {'type': 'integer'}},
        'canhotos_distintos': {'type': 'integer'},
        'observacao': {'type': 'string'},
    },
    'required': ['repeticoes', 'canhotos_por_imagem', 'canhotos_distintos', 'observacao'],
    'additionalProperties': False,
}


def contar_juntas(client, imagens, por_foto):
    """UMA chamada com as fotos (bytes JPEG) de um CT-e → {repeticoes, canhotos_por_imagem, canhotos_distintos, …},
    com `v`, `_modelo` e `_uso`; recusa → {'_recusa': ...}."""
    conteudo = []
    for i, b in enumerate(imagens, 1):
        conteudo += [{'type': 'text', 'text': f'Imagem {i}:'}, _bloco(base64.b64encode(b).decode())]
    por = '; '.join(f'imagem {i}: {n}' for i, n in enumerate(por_foto, 1))
    conteudo.append({'type': 'text', 'text': PROMPT_CONTAGEM.format(n=len(imagens), por=por)})
    r = client.beta.messages.create(
        model=MODELO, max_tokens=4000,
        betas=['server-side-fallback-2026-07-01'], fallbacks='default',
        output_config={'effort': ESFORCO, 'format': {'type': 'json_schema', 'schema': ESQUEMA_CONTAGEM}},
        messages=[{'role': 'user', 'content': conteudo}])
    uso = {'entrada': r.usage.input_tokens, 'saida': r.usage.output_tokens}
    if r.stop_reason == 'refusal':
        cat = getattr(r.stop_details, 'category', None) if r.stop_details else None
        return {'_recusa': cat or 'sem categoria', 'v': VERSAO_CONTAGEM, '_modelo': r.model, '_uso': uso}
    d = json.loads(next((x.text for x in r.content if x.type == 'text'), ''))
    d.update(v=VERSAO_CONTAGEM, _modelo=r.model, _uso=uso)
    return d


def contagens_a_fazer(cur, pacote, regs, grupos, ctrcs, limite=LIMITE_CONTAGEM):
    """Os CT-e que precisam da contagem conjunta: palete "1 canhoto a mais", a conferência travada SÓ por falta do
    canhoto da NF de palete, canhotos em 2 ou mais fotos e a soma das fotos fecharia a conta (a foto com mais canhotos,
    sozinha, não fecha) — sem contagem em vigor. → [(ctrc, [(sha, arquivo, canhotos sem nº)], todas as imagens)]"""
    import comprovantes as cp
    if not ctrcs:
        return []
    cur.execute("SELECT to_regclass('comprov_palete_local')")
    r = cur.fetchone()
    locais = cp.palete_locais(cur) if r and r[0] else {}
    out = []
    for ctrc, _v, _m, leituras, nfs, cont, _sx in ctes_a_conferir(cur, ctrcs):
        e = pacote['ctes'].get(ctrc)
        if cont or not e or nfs is None:
            continue
        ctx = cp.contexto_conferencia(e, regs, grupos, locais)
        nfp = nf_de(ctx.get('nf_palete'))
        if ctx.get('palete') != PALETE_CONTAGEM or not nfp:
            continue
        base = {**e, **ctx, 'nfs_xml': cp.nfs_canhoto(nfs)}
        v, mot = conferir(leituras, base, cp.exige_do_cte(e, regs, grupos))
        if v != 'canhoto_pendente' or not mot.startswith('falta o canhoto da NF de palete'):
            continue
        nfs_ct = set(base['nfs_xml'] or ()) - {nfp}
        ls = [l for l in leituras if l and not l.get('_recusa') and not l.get('_erro')]
        com_n, por_foto = _contagem_por_foto(ls, nfs_ct)
        if not nfs_ct or sum(1 for n in por_foto if n) < 2 or len(com_n) + sum(por_foto) < len(nfs_ct) + 1:
            continue
        cur.execute("SELECT imagens FROM comprov_cte WHERE ctrc = %s", (ctrc,))
        imagens = list(cur.fetchone()[0] or [])
        cur.execute("SELECT sha256, arquivo, leitura FROM comprov_imagem WHERE sha256 = ANY(%s)", (imagens,))
        fotos = []
        for sha, arq, lt in cur.fetchall():
            lt = lt if isinstance(lt, dict) else json.loads(lt or '{}')
            n = sum(1 for x in (lt.get('canhotos_nf') or []) + (lt.get('formularios_nf') or []))
            if n:
                fotos.append((sha, arq, n))
        if 2 <= len(fotos) <= MAX_FOTOS_CONTAGEM:
            out.append((ctrc, sorted(fotos), imagens))
        if len(out) >= limite:
            break
    return out


def gravar_contagem(cur, ctrc, cont):
    cur.execute("UPDATE comprov_cte SET contagem = %s WHERE ctrc = %s", (json.dumps(cont, ensure_ascii=False), ctrc))


def conferir_lidos(get_db, pacote, regs, grupos):
    """O veredito dos CT-e que já têm todas as imagens lidas — grava só o que mudou. Só código, sem chamar a IA
    (sem custo): roda no fim de cada rodada e ao subir o servidor (03/12/2026: a 1ª rodada foi parada no meio e as
    imagens lidas ficaram sem veredito; 04/12: a comparação v2 refaz o veredito do que já foi lido).
    → {veredito: n} dos que mudaram"""
    conn = get_db()
    try:
        with conn.cursor() as cur:
            out = conferir_cur(cur, pacote, regs, grupos)
        conn.commit()
    finally:
        conn.close()
    return out


def rodar(get_db, pacote, regs, grupos, limite=40, client=None, log=print):
    """Lê até `limite` imagens novas dos saldos programados e dá o veredito dos CT-e que ficaram com todas as
    imagens lidas. Precisa de ANTHROPIC_API_KEY (ou outra credencial do SDK) só se houver imagem a ler. → resumo."""
    import comprovantes as cp
    conn = get_db()
    tot = {'imagens': 0, 'recusas': 0, 'erros': 0, 'entrada': 0, 'saida': 0, 'contagens': 0, 'vereditos': {}}
    try:
        with conn.cursor() as cur:
            pendentes = imagens_a_ler(cur, limite, ctes_da_fila(pacote, regs, grupos),
                                      ctes_da_fila(pacote, regs, grupos, 'form_nf')
                                      | ctes_da_fila(pacote, regs, grupos, so=precisa_v5))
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
        # 09/12/2026: a contagem conjunta (as fotos de um CT-e juntas) — depois das leituras desta rodada. Um erro aqui
        # não derruba a rodada (as leituras e os vereditos seguem)
        try:
            with conn.cursor() as cur:
                cands = contagens_a_fazer(cur, pacote, regs, grupos,
                                          ctes_da_fila(pacote, regs, grupos, so=lambda e, r: r.get('palete') == PALETE_CONTAGEM))
        except Exception as e:
            conn.rollback()
            cands = []
            tot['erros'] += 1
            log(f'comprovantes_ia: contagem conjunta: {e.__class__.__name__}: {str(e)[:160]}')
        if cands and client is None:
            import anthropic
            client = anthropic.Anthropic()
        for ctrc, fotos, imagens in cands:
            try:
                bs = []
                for _sha, arq, _n in fotos:
                    with open(os.path.join(cp.pasta_imagens(), arq), 'rb') as fh:
                        bs.append(fh.read())
                cont = contar_juntas(client, bs, [n for _s, _a, n in fotos])
            except Exception as e:
                tot['erros'] += 1
                log(f'comprovantes_ia: contagem {ctrc}: {e.__class__.__name__}: {str(e)[:160]}')
                continue
            cont['imagens'] = sorted(imagens)
            cont['fotos'] = [s for s, _a, _n in fotos]
            tot['contagens'] += 1
            tot['entrada'] += cont['_uso']['entrada']
            tot['saida'] += cont['_uso']['saida']
            with conn.cursor() as cur:
                gravar_contagem(cur, ctrc, cont)
            conn.commit()
    finally:
        conn.close()
    tot['vereditos'] = conferir_lidos(get_db, pacote, regs, grupos)
    tot['fim'] = datetime.now(timezone.utc).isoformat()
    return tot
