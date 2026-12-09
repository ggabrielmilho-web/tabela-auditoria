# -*- coding: utf-8 -*-
"""Robô dos e-mails "Reembolso Carregamento Pallets Nestlé x {destino} {B10} - {dd/mm}" (04/12/2026).

O pedido de reembolso da descarga chega por e-mail na caixa do CRM (EMAIL_REEMBOLSO_CAIXA): a planilha
"Formulário CARREGAMENTO.xlsx" (motorista, placas, carga B10, valor), o recibo assinado (foto ou PDF) e um print
do portal da Nestlé com a ocorrência e "A descarga no valor R$ X foi aprovada". O CRM conferia isso abrindo o
e-mail; agora o robô guarda tudo como comprovante da descarga:

  * os arquivos (recibo, print, planilha) e um PDF do próprio e-mail viram anexos da descarga
    (`acomp_desc_anexo`, os mesmos do Acompanhamento) no CT-e da carga B10 — aparecem na viagem do Acompanhamento
    e na coluna "Comprovante" da aba Descargas Nestlé do CRM;
  * da planilha, só o que a conferência usa (data, motorista sem CPF, placas, cliente, local, B10, valor) — os
    dados bancários ficam só na planilha anexada;
  * do print, a ocorrência e o valor aprovado, lidos pelo gpt-4.1-mini (Sonnet NÃO: decisão de custo, 04/12/2026).
    Cada print é lido DUAS vezes e só vale o que as duas leituras derem igual e na forma certa (ocorrência
    `12` + 6 dígitos; valor "250,00"); o resto fica "conferir". A IA não decide nada: quem compara aprovado ×
    formulário × pago no 477 é o código, e a diferença só vira aviso na linha;
  * "CANCELAR" no assunto marca o reembolso daquela carga como cancelado (vale até chegar outro pedido dela).

"Cobrança de Carregamento Nestlé Pallets {B10}" (09/12/2026) entra pelo mesmo caminho: é o pedido de fazer o
recibo e cobrar a receita da Nestlé. Vem com menos dados — sem planilha, só o texto ("Somente fazer o recibo
R$ 250,00…") e o print do portal. O valor pedido sai do texto do e-mail (um único "R$ 999,99" no texto) e é
comparado com o aprovado como o da planilha; os anexos e a aba dizem "cobrança" em vez de "reembolso".

Teste da IA (04/12/2026, 45 e-mails reais): gabarito à mão 26/26; ocorrência igual nas duas leituras em 42 de 42
prints; aprovado × formulário bateu 32/34 e as 2 diferenças eram erros reais. Imagem minúscula (pixel de
rastreio) travava a chamada: não vai para a IA.

Só leitura no Gmail (Service Account com delegação, escopo gmail.readonly). A credencial lê QUALQUER caixa do
domínio: nunca no repositório (público) — vem de EMAIL_REEMBOLSO_SA_FILE (docker secret) ou EMAIL_REEMBOLSO_SA_JSON.
Sem credencial o robô não liga. Cada e-mail é processado uma vez (id do Gmail); o que falhou tenta de novo.
"""
import base64
import hashlib
import html
import io
import json
import os
import re
import time
import unicodedata
from datetime import date, datetime, timedelta, timezone

import crm_descargas as cd

GMAIL = 'https://gmail.googleapis.com/gmail/v1/users/me'
ESCOPO = 'https://www.googleapis.com/auth/gmail.readonly'
ASSUNTOS = ('Reembolso Carregamento', 'Cobrança de Carregamento', 'Cobranca de Carregamento')   # 09/12: + cobrança
INTERVALO_SEG = 15 * 60
POR = 'robô e-mail'
MODELO = 'gpt-4.1-mini'
MAX_TENTATIVAS = 5             # erro (Gmail, BI, IA): tenta de novo nos ciclos seguintes
DIAS_PROCURA_CTE = 45          # e-mail sem CT-e achado: procura o CT-e de novo por até 45 dias
IMG_MIN_BYTES = 5000           # menor que isto é pixel de rastreio / ícone: não é anexo nem vai para a IA
IMG_MAX_IA = 4                 # imagens por e-mail lidas pela IA (o print é uma; recibo pode ser outra)
# a assinatura de e-mail do remetente (image002.png, 18.223 bytes, em todos os e-mails): não é comprovante
BRT = timezone(timedelta(hours=-3))
IGNORAR_SHA = {'318ad2c71da05e5a6f006122a1046fc374e5893c7bd914023ae23f685d299e38'}

DDL = """
CREATE TABLE IF NOT EXISTS crm_email_reembolso (
    gmail_id      TEXT PRIMARY KEY,
    caixa         TEXT NOT NULL,
    recebido_em   TIMESTAMPTZ,
    assunto       TEXT,
    remetente     TEXT,
    tipo          TEXT NOT NULL,           -- pedido | cancelar | resposta (RES/ENC: ignorado)
    b10           TEXT,                    -- a carga Nestlé (assunto; senão a NF da planilha)
    formulario    JSONB,                   -- só o que a conferência usa (ver `ler_formulario`)
    ia            JSONB,                   -- as leituras de cada imagem (para auditar a IA)
    ocorrencia    TEXT,
    aprovado      NUMERIC(12,2),
    solicitado    NUMERIC(12,2),
    ia_status     TEXT,                    -- ok | sem_aprovacao | conferir | sem_print | desligada | erro
    ctrc          TEXT,                    -- o CT-e em que os anexos foram gravados (NULL = ainda não achado)
    anexos        TEXT[] NOT NULL DEFAULT '{}',   -- uid em acomp_desc_anexo
    situacao      TEXT NOT NULL,           -- feito | sem_cte | erro | ignorado
    erro          TEXT,
    tentativas    INT NOT NULL DEFAULT 0,
    processado_em TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS crm_email_reembolso_b10 ON crm_email_reembolso (b10);
"""


def garantir_tabela(cur):
    cur.execute("SET LOCAL lock_timeout = '5s'")
    cur.execute(DDL)


# ── Configuração ────────────────────────────────────────────────────────────────

def caixa():
    return os.getenv('EMAIL_REEMBOLSO_CAIXA', 'crm02@rizzalog.com.br').strip()


def desde():
    return cd.DESDE


def credencial():
    """dict da Service Account, ou None (robô desligado)."""
    bruto = os.getenv('EMAIL_REEMBOLSO_SA_JSON', '').strip()
    if not bruto:
        p = os.getenv('EMAIL_REEMBOLSO_SA_FILE', '/run/secrets/gmail_sa.json')
        if p and os.path.isfile(p):
            with open(p, encoding='utf-8') as fh:
                bruto = fh.read()
    try:
        return json.loads(bruto) if bruto else None
    except ValueError:
        return None


def ligado():
    return (os.getenv('EMAIL_REEMBOLSO', 'true').strip().lower() not in ('0', 'false', 'nao', 'não')
            and credencial() is not None)


def ia_ligada():
    return (os.getenv('EMAIL_REEMBOLSO_IA', 'true').strip().lower() not in ('0', 'false', 'nao', 'não')
            and bool(os.getenv('OPENAI_API_KEY')))


# ── Funções puras (testadas em _teste_email_reembolso.py) ───────────────────────

RE_RESPOSTA = re.compile(r'^\s*(RES|RE|ENC|FW|FWD|TR)\s*:', re.I)
RE_OCORRENCIA = re.compile(r'^12\d{6}$')
RE_VALOR = re.compile(r'^\d{1,3}(\.\d{3})*,\d{2}$|^\d+,\d{2}$')


def tipo_do_assunto(assunto):
    s = str(assunto or '')
    if RE_RESPOSTA.match(s):
        return 'resposta'
    return 'cancelar' if 'CANCEL' in s.upper() else 'pedido'


def especie(assunto):
    """'cobrança' (Cobrança de Carregamento, 09/12/2026) ou 'reembolso' — só muda o nome nos anexos e na aba."""
    return 'cobrança' if 'COBRANCA' in _norm(assunto) else 'reembolso'


RE_VALOR_TEXTO = re.compile(r'R\$\s*(\d{1,3}(?:\.\d{3})*,\d{2}|\d+,\d{2})')


def valor_do_texto(texto):
    """O valor pedido no texto do e-mail ("Somente fazer o recibo R$ 250,00") — só se for UM valor (um ou mais
    "R$ 250,00" iguais); dois valores diferentes = não sabe qual, fica sem."""
    vs = {valor_br(x) for x in RE_VALOR_TEXTO.findall(str(texto or ''))} - {None}
    return vs.pop() if len(vs) == 1 else None


def valor_br(s):
    """'1.234,50' → 1234.5; fora da forma "999,99" → None (um "30000" não vira trezentos)."""
    s = str(s or '').strip().replace('R$', '').strip()
    if not RE_VALOR.match(s):
        return None
    return round(float(s.replace('.', '').replace(',', '.')), 2)


def _norm(s):
    s = unicodedata.normalize('NFKD', str(s or '')).encode('ascii', 'ignore').decode().upper()
    return re.sub(r'\s+', ' ', s).strip()


_ROTULOS = {'DATA': 'data', 'MOTORISTA': 'motorista', 'CAVALO': 'cavalo', 'CARRETA': 'carreta', 'CLIENTE': 'cliente',
            'EMITENTE': 'emitente', 'LOCAL CARREGAMENTO': 'local', 'NF': 'nf', 'VALOR TOTAL': 'valor'}


def campos_formulario(celulas):
    """[[valor da célula, ...] por linha] → só os campos que a conferência usa. O rótulo é uma célula e o valor
    a próxima célula preenchida à direita. O CPF sai do nome do motorista; banco/PIX não ficam (a planilha
    inteira vai anexada)."""
    out = {}
    for linha in celulas:
        vals = list(linha)
        for i, v in enumerate(vals):
            k = _ROTULOS.get(_norm(v))
            if not k or k in out:
                continue
            prox = next((x for x in vals[i + 1:] if x not in (None, '') and str(x).strip()), None)
            if prox is None or _norm(prox) in _ROTULOS:
                continue
            out[k] = prox
    f = {}
    if isinstance(out.get('data'), (datetime, date)):
        f['data'] = out['data'].strftime('%Y-%m-%d')
    elif out.get('data'):
        f['data'] = str(out['data']).strip()[:20]
    if out.get('motorista'):
        f['motorista'] = re.split(r'\bCPF\b|\d{3}\.?\d{3}\.?\d{3}', str(out['motorista']), flags=re.I)[0].strip(' -:')[:80]
    for k in ('cavalo', 'carreta'):
        if out.get(k):
            f[k] = re.sub(r'[^A-Z0-9]', '', str(out[k]).upper())[:8]
    for k in ('cliente', 'emitente', 'local'):
        if out.get(k):
            f[k] = str(out[k]).strip()[:80]
    if out.get('nf'):
        b = cd.cargas_b10(out['nf'])
        f['nf'] = b[0] if b else str(out['nf']).strip()[:30]
    v = out.get('valor')
    if isinstance(v, (int, float)):
        f['valor'] = round(float(v), 2)
    elif v:
        f['valor'] = valor_br(str(v)) or valor_br(str(v).replace('R$', '').strip() + ',00')
    return f


def consolidar_ia(leituras):
    """[{'img', 'l1', 'l2'}] (duas leituras por imagem) → (ocorrencia, aprovado, solicitado, status).

    Só vale o campo que as DUAS leituras deram igual e na forma certa. Status:
      ok            ocorrência e valor aprovado lidos e conferidos;
      sem_aprovacao o print não tem a frase de aprovação (ainda "verificando") — ocorrência pode vir;
      conferir      as leituras discordam ou saiu fora da forma: alguém olha o print;
      sem_print     nenhuma imagem é print do portal (as duas leituras dizem que não)."""
    prints, duvida = [], False
    for x in leituras:
        a, b = x.get('l1') or {}, x.get('l2') or {}
        if a.get('eh_print_portal') != b.get('eh_print_portal'):
            duvida = True
            continue
        if a.get('eh_print_portal'):
            prints.append((a, b))
    if not prints:
        return None, None, None, 'conferir' if duvida else 'sem_print'
    ocs, aps, sols = set(), set(), set()
    for a, b in prints:
        for campo, dest, ok, decide in (('ocorrencia', ocs, lambda s: RE_OCORRENCIA.match(s), True),
                                        ('valor_aprovado', aps, valor_br, True),
                                        ('valor_solicitado', sols, valor_br, False)):
            va, vb = str(a.get(campo) or '').strip(), str(b.get(campo) or '').strip()
            if not va and not vb:
                continue
            if va != vb or not ok(va):
                duvida = duvida or decide   # o solicitado é só informação: divergir nele não manda conferir
                continue
            dest.add(va)
    oc = next(iter(ocs)) if len(ocs) == 1 else None
    ap = valor_br(next(iter(aps))) if len(aps) == 1 else None
    so = valor_br(next(iter(sols))) if len(sols) == 1 else None
    if len(ocs) > 1 or len(aps) > 1:
        duvida = True
    if duvida:
        return oc, ap, so, 'conferir'
    return oc, ap, so, 'ok' if ap is not None and oc else 'sem_aprovacao'


def _moeda(v):
    return f'R$ {v:,.2f}'.replace(',', 'X').replace('.', ',').replace('X', '.')


def avisos(r, pago):
    """O pedido de reembolso da carga (`r`, de `por_b10`) × o valor pago no 477 (`pago`, a linha da aba) → avisos
    para quem confere. Só compara o que foi lido com certeza."""
    out = []
    if r.get('cancelado_em'):
        out.append(f"Reembolso CANCELADO por e-mail em {r['cancelado_em']}"
                   + (f' — mas há {_moeda(pago)} pago no 477' if pago else ''))
    ap, fv = r.get('aprovado'), (r.get('formulario') or {}).get('valor')
    if ap is not None and fv is not None and abs(ap - fv) >= 0.01:
        quem = 'o e-mail' if (r.get('formulario') or {}).get('origem') == 'texto do e-mail' else 'o formulário'
        out.append(f'A Nestlé aprovou {_moeda(ap)} e {quem} pediu {_moeda(fv)}')
    if ap is not None and pago and abs(ap - pago) >= 0.01:
        out.append(f'Pago {_moeda(pago)} no 477 e a Nestlé aprovou {_moeda(ap)}')
    if r.get('ia_status') == 'conferir':
        out.append('A leitura do print não conferiu (as duas leituras discordaram): olhar o print')
    elif r.get('ia_status') == 'sem_aprovacao':
        out.append('O print do e-mail não mostra a descarga aprovada')
    elif r.get('ia_status') == 'sem_print':
        out.append('O e-mail não trouxe print do portal da Nestlé')
    elif r.get('ia_status') == 'erro':
        out.append('A IA não conseguiu ler o print: olhar o print')
    return out


# ── Gmail (REST, só leitura) ────────────────────────────────────────────────────

class Gmail:
    def __init__(self, info, conta):
        from google.oauth2 import service_account
        self.cred = service_account.Credentials.from_service_account_info(info, scopes=[ESCOPO], subject=conta)

    def _h(self):
        from google.auth.transport.requests import Request
        if not self.cred.valid:
            self.cred.refresh(Request())
        return {'Authorization': 'Bearer ' + self.cred.token}

    def get(self, caminho, **params):
        import requests
        r = requests.get(GMAIL + caminho, headers=self._h(), params=params, timeout=60)
        r.raise_for_status()
        return r.json()

    def ids(self, q):
        out, tok = [], None
        while True:
            j = self.get('/messages', q=q, maxResults=100, **({'pageToken': tok} if tok else {}))
            out += [m['id'] for m in j.get('messages', [])]
            tok = j.get('nextPageToken')
            if not tok or len(out) >= 2000:
                return out

    def mensagem(self, mid):
        """→ {'id', 'recebido_em' (UTC), 'cab': {...}, 'texto', 'html', 'partes': [{nome, mime, dados, inline, cid}]}."""
        m = self.get(f'/messages/{mid}', format='full')
        cab = {h['name'].lower(): h['value'] for h in m['payload'].get('headers', [])}
        out = {'id': mid, 'cab': cab, 'texto': '', 'html': '', 'partes': [],
               'recebido_em': datetime.fromtimestamp(int(m.get('internalDate', 0)) / 1000, tz=timezone.utc)}

        def corpo(p):
            b = p.get('body') or {}
            if b.get('data'):
                return base64.urlsafe_b64decode(b['data'])
            if b.get('attachmentId'):
                a = self.get(f"/messages/{mid}/attachments/{b['attachmentId']}")
                return base64.urlsafe_b64decode(a['data'])
            return b''

        def anda(p):
            mime = (p.get('mimeType') or '').lower()
            hs = {h['name'].lower(): h['value'] for h in p.get('headers', []) or []}
            nome = p.get('filename') or ''
            if nome or mime.startswith('image/'):
                out['partes'].append({'nome': nome or 'imagem', 'mime': mime, 'dados': corpo(p),
                                      'cid': hs.get('content-id', '').strip('<> '),
                                      'inline': 'inline' in hs.get('content-disposition', '').lower() or bool(hs.get('content-id'))})
            elif mime == 'text/plain' and not out['texto']:
                out['texto'] = corpo(p).decode('utf-8', 'replace')
            elif mime == 'text/html' and not out['html']:
                out['html'] = corpo(p).decode('utf-8', 'replace')
            for x in p.get('parts', []) or []:
                anda(x)
        anda(m['payload'])
        return out


def _brt(dt):
    """datetime com fuso (o do Gmail em UTC, o do Postgres no fuso da sessão) → Brasília. Sem fuso = UTC."""
    return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).astimezone(BRT)


def _texto_do_html(h):
    h = re.sub(r'(?is)<(script|style|head)\b.*?</\1>', ' ', h or '')
    h = re.sub(r'(?i)<br\s*/?>|</(p|div|tr|li|h\d)>', '\n', h)
    h = html.unescape(re.sub(r'<[^>]+>', ' ', h))
    return re.sub(r'[ \t\r\f\v]+', ' ', re.sub(r'\n\s*\n+', '\n\n', h)).strip()


def texto_do_email(m):
    t = (m.get('texto') or '').strip() or _texto_do_html(m.get('html'))
    t = re.sub(r'\[?cid:[^\]\s]+\]?', '', t)          # o marcador da imagem do corpo (a imagem vai no PDF)
    return re.sub(r'\n\s*\n\s*\n+', '\n\n', t).strip()


# ── Planilha, IA, PDF ───────────────────────────────────────────────────────────

def ler_formulario(dados):
    from openpyxl import load_workbook
    wb = load_workbook(io.BytesIO(dados), data_only=True, read_only=True)
    ws = next((w for w in wb.worksheets if _norm(w.title) == 'PEDIDO DESCARGA'), wb.worksheets[0])
    return campos_formulario([list(r) for r in ws.iter_rows(max_row=60, max_col=12, values_only=True)])


PROMPT = """A imagem pode ser um print do portal de transportes de um cliente, em uma destas telas:
(a) "Mensagens :: Embarque": lista de mensagens com data/hora e nome entre colchetes, "Ocorrência Relacionada",
textos como "Cobrança de Descarga solicitada no valor R$ ...", "A descarga no valor R$ ... foi aprovada";
(b) "Ocorrências": ficha da ocorrência (Ocorrência, Destino, Data de Inclusão, Status, SubMotivo) com as mensagens embaixo;
ou um recorte de uma delas. Também pode ser outra coisa (logotipo, assinatura de e-mail, foto de recibo ou nota,
planilha) — nesse caso eh_print_portal = false e todos os outros campos vazios.

Transcreva SÓ o que está escrito, sem deduzir; copie os números dígito por dígito. Campo que não aparece ou não dá
para ler com certeza: string vazia.
- ocorrencia: o número da ocorrência ("Ocorrência Relacionada", "Ocorrência" ou "Selecionar Ocorrência"). Se
  aparecerem números de ocorrência diferentes, o da mensagem de cobrança/aprovação da descarga.
- valor_solicitado: o valor em "Cobrança de Descarga solicitada no valor R$ ...", só os números (ex.: "250,00").
- valor_aprovado: o valor da frase "A descarga no valor R$ ... foi aprovada" (ou "esta aprovada a cobrança de ..."),
  só os números. Sem frase de aprovação: vazio (não copie o solicitado).
- aprovado_por: o nome entre colchetes da mensagem de aprovação.
- aprovado_em: data e hora da mensagem de aprovação, como está escrito."""
CAMPOS_IA = ('ocorrencia', 'valor_solicitado', 'valor_aprovado', 'aprovado_por', 'aprovado_em')
ESQUEMA = {'type': 'object', 'additionalProperties': False,
           'properties': dict({'eh_print_portal': {'type': 'boolean'}}, **{k: {'type': 'string'} for k in CAMPOS_IA}),
           'required': ['eh_print_portal', *CAMPOS_IA]}


def _ampliar(dados):
    """2× até 1.600 px de largura: na imagem original a IA trocava dígitos da ocorrência (teste v1)."""
    from PIL import Image
    im = Image.open(io.BytesIO(dados)).convert('RGB')
    if im.width < 1400:
        f = 2 if im.width * 2 <= 1600 else 1600 / im.width
        im = im.resize((int(im.width * f), int(im.height * f)), Image.LANCZOS)
    buf = io.BytesIO()
    im.save(buf, 'PNG')
    return buf.getvalue()


def ler_print(cliente, dados):
    url = 'data:image/png;base64,' + base64.b64encode(_ampliar(dados)).decode()
    r = cliente.chat.completions.create(
        model=MODELO, temperature=0,
        response_format={'type': 'json_schema', 'json_schema': {'name': 'print', 'strict': True, 'schema': ESQUEMA}},
        messages=[{'role': 'user', 'content': [{'type': 'text', 'text': PROMPT},
                                               {'type': 'image_url', 'image_url': {'url': url, 'detail': 'high'}}]}])
    return json.loads(r.choices[0].message.content)


def imagens_para_ia(partes):
    """As imagens que podem ser o print: as do corpo do e-mail primeiro, depois as anexadas."""
    imgs = [p for p in partes if p['mime'].startswith('image/') and _util(p)]
    return sorted(imgs, key=lambda p: not p['inline'])[:IMG_MAX_IA]


def _util(p):
    return (len(p['dados']) >= IMG_MIN_BYTES or not p['mime'].startswith('image/')) \
        and hashlib.sha256(p['dados']).hexdigest() not in IGNORAR_SHA and len(p['dados']) > 0


def pdf_do_email(m, partes):
    """O "print do e-mail": cabeçalho, texto e as imagens do corpo, e a lista dos anexos — um PDF."""
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.lib.units import cm
    from reportlab.platypus import Image as RLImage, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
    from xml.sax.saxutils import escape
    est = getSampleStyleSheet()
    cab = m['cab']
    rec = _brt(m['recebido_em']).strftime('%d/%m/%Y %H:%M')
    hist = [Paragraph(escape(cab.get('subject', '')), est['Heading3'])]
    t = Table([[Paragraph('<b>%s</b>' % k, est['BodyText']), Paragraph(escape(v or ''), est['BodyText'])]
               for k, v in (('De', cab.get('from')), ('Para', cab.get('to')), ('Cc', cab.get('cc')), ('Data', rec))
               if v], colWidths=[2 * cm, 15 * cm])
    t.setStyle(TableStyle([('VALIGN', (0, 0), (-1, -1), 'TOP'), ('LINEBELOW', (0, -1), (-1, -1), 0.5, '#999999')]))
    hist += [t, Spacer(1, 8)]
    for par in texto_do_email(m).split('\n'):
        hist.append(Paragraph(escape(par) or '&nbsp;', est['BodyText']))
    larg = 17 * cm
    for p in partes:
        if p['inline'] and p['mime'].startswith('image/') and _util(p):
            try:
                from PIL import Image
                w, h = Image.open(io.BytesIO(p['dados'])).size
                f = min(1.0, larg / w, 22 * cm / h)
                hist += [Spacer(1, 6), RLImage(io.BytesIO(p['dados']), width=w * f, height=h * f)]
            except Exception:
                pass
    anex = [p['nome'] for p in partes if not p['inline'] and _util(p)]
    if anex:
        hist += [Spacer(1, 8), Paragraph('<b>Anexos:</b> ' + escape(' · '.join(anex)), est['BodyText'])]
    buf = io.BytesIO()
    SimpleDocTemplate(buf, pagesize=A4, leftMargin=2 * cm, rightMargin=2 * cm, topMargin=1.5 * cm,
                      bottomMargin=1.5 * cm, title=cab.get('subject', '')).build(hist)
    return buf.getvalue()


# ── Achar o CT-e da carga ───────────────────────────────────────────────────────

def cte_da_carga(b10, quando, linhas, idx):
    """B10 → o CT-e: o da linha da aba Descargas com a carga (respeita o CT-e digitado à mão); sem linha (o
    reembolso chega antes do pagamento no 477), a mesma escolha da aba pela carga (`_escolha_b10`) com a data
    do e-mail. → (ctrc ou None, como achou)."""
    for l in linhas or []:
        if l.get('ctrc') and b10 in str(l.get('transporte') or '').replace(' ', '').split(','):
            return l['ctrc'], 'pela linha da aba Descargas ' + str(l.get('lancto') or '')
    cands = (idx or {}).get('b10', {}).get(b10)
    if cands:
        e = cd._escolha_b10(cands, quando, {}, b10)
        return e['cte'], e['cte_criterio']
    return None, None


# ── Processar ───────────────────────────────────────────────────────────────────

def _desc(m, o_que):
    rec = _brt(m['recebido_em']).strftime('%d/%m/%Y')
    de = re.sub(r'\s*<.*', '', m['cab'].get('from', '')).strip('" ') or m['cab'].get('from', '')
    return f"{o_que} — e-mail de {especie(m['cab'].get('subject'))} de {rec} ({de})"[:300]


def ler_pedido(m, ia_cliente):
    """Planilha + print (fora de transação: a IA leva segundos). → {b10, formulario, ia, ocorrencia, aprovado,
    solicitado, ia_status, prints (nomes das imagens que são print)}. Falha da IA não segura o comprovante:
    vira ia_status 'erro' e o aviso manda olhar o print."""
    partes = [p for p in m['partes'] if _util(p)]
    form = {}
    for p in partes:
        if p['nome'].lower().endswith(('.xlsx', '.xlsm')):
            try:
                form = ler_formulario(p['dados'])
                break
            except Exception as e:
                form = {'erro': str(e)[:200]}
    if not form:   # sem planilha (a "Cobrança de Carregamento" não traz): o valor pedido vem do texto do e-mail
        v = valor_do_texto(texto_do_email(m))
        if v is not None:
            form = {'valor': v, 'origem': 'texto do e-mail'}
    b10 = (cd.cargas_b10(m['cab'].get('subject')) or [form.get('nf')])[0]
    leituras, ia_status, oc, ap, so = [], 'desligada', None, None, None
    if ia_cliente is not None:
        try:
            for p in imagens_para_ia(partes):
                leituras.append({'img': p['nome'], 'bytes': len(p['dados']),
                                 'l1': ler_print(ia_cliente, p['dados']), 'l2': ler_print(ia_cliente, p['dados'])})
            oc, ap, so, ia_status = consolidar_ia(leituras)
        except Exception as e:
            leituras.append({'erro': str(e)[:300]})
            ia_status = 'erro'
    prints = {x['img'] for x in leituras if (x.get('l1') or {}).get('eh_print_portal') and (x.get('l2') or {}).get('eh_print_portal')}
    return {'b10': b10, 'formulario': form, 'ia': leituras, 'ocorrencia': oc, 'aprovado': ap, 'solicitado': so,
            'ia_status': ia_status, 'prints': prints}


def anexar(cur, m, b10, ctrc, prints, salvar_anexo):
    """Os arquivos do e-mail (sem assinatura nem pixel) + o PDF do e-mail → anexos da descarga. → [uid]."""
    viagem = f'EMAIL:{b10 or m["id"]}'
    ctes = [ctrc] if ctrc else []
    uids = []
    for i, p in enumerate([p for p in m['partes'] if _util(p)]):
        nome, eh_print = p['nome'], p['nome'] in prints
        if eh_print:
            nome = f'print portal Nestlé {b10 or ""}'.strip() + f' {i}.png'
        elif nome == 'imagem' or re.fullmatch(r'image\d+\.\w+', nome, re.I):
            nome = f'imagem do e-mail {i}' + {'image/jpeg': '.jpg', 'image/png': '.png', 'image/gif': '.gif'}.get(p['mime'], '')
        o_que = ('print do portal' if eh_print else 'planilha do pedido' if nome.lower().endswith(('.xlsx', '.xlsm'))
                 else 'recibo/anexo')
        uids.append(salvar_anexo(cur, viagem, ctes, ctrc, nome, p['dados'], _desc(m, o_que), POR)['uid'])
    uids.append(salvar_anexo(cur, viagem, ctes, ctrc, f'e-mail {especie(m["cab"].get("subject"))} {b10 or ""}'.strip() + '.pdf',
                             pdf_do_email(m, m['partes']), _desc(m, 'o e-mail'), POR)['uid'])
    return list(dict.fromkeys(uids))


def _gravar(cur, m, cx, tipo, situacao, **k):
    cur.execute("""
        INSERT INTO crm_email_reembolso (gmail_id, caixa, recebido_em, assunto, remetente, tipo, b10, formulario, ia,
                    ocorrencia, aprovado, solicitado, ia_status, ctrc, anexos, situacao, erro, tentativas)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
        ON CONFLICT (gmail_id) DO UPDATE SET b10 = EXCLUDED.b10, formulario = EXCLUDED.formulario, ia = EXCLUDED.ia,
            ocorrencia = EXCLUDED.ocorrencia, aprovado = EXCLUDED.aprovado, solicitado = EXCLUDED.solicitado,
            ia_status = EXCLUDED.ia_status, ctrc = EXCLUDED.ctrc, anexos = EXCLUDED.anexos,
            situacao = EXCLUDED.situacao, erro = EXCLUDED.erro, tentativas = EXCLUDED.tentativas, processado_em = now()""",
                (m['id'], cx, m.get('recebido_em'), (m.get('cab') or {}).get('subject'), (m.get('cab') or {}).get('from'),
                 tipo, k.get('b10'), json.dumps(k.get('formulario') or {}, ensure_ascii=False, default=str),
                 json.dumps(k.get('ia') or [], ensure_ascii=False, default=str), k.get('ocorrencia'), k.get('aprovado'),
                 k.get('solicitado'), k.get('ia_status'), k.get('ctrc'), k.get('anexos') or [], situacao,
                 (str(k['erro'])[:500] if k.get('erro') else None), k.get('tentativas', 0)))


def cancelar_anteriores(cur, b10, excluir_anexo):
    """CANCELAR da carga → os anexos dos pedidos ANTES do último cancelamento saem da descarga (exclusão lógica,
    como a do Acompanhamento; o arquivo fica). O e-mail cancelado costuma ser o errado (caso real de 09/10/2026: o
    print era de outra carga). O arquivo igual que um pedido depois do cancelamento reaproveitou (mesmo uid) fica.
    → quantos saíram."""
    if not b10:
        return 0
    cur.execute("""SELECT max(recebido_em) FROM crm_email_reembolso
                    WHERE b10 = %s AND tipo = 'cancelar' AND situacao = 'feito'""", (b10,))
    ate = cur.fetchone()[0]
    if ate is None:
        return 0
    cur.execute("""SELECT recebido_em > %s, anexos FROM crm_email_reembolso
                    WHERE b10 = %s AND tipo = 'pedido' AND situacao IN ('feito', 'sem_cte')""", (ate, b10))
    antes, depois = set(), set()
    for apos, uids in cur.fetchall():
        (depois if apos else antes).update(uids or [])
    n = 0
    for uid in sorted(antes - depois):
        cur.execute('SELECT 1 FROM acomp_desc_anexo WHERE uid = %s AND excluido_em IS NULL', (uid,))
        if cur.fetchone():
            excluir_anexo(cur, uid, POR + ' (pedido cancelado por e-mail)')
            n += 1
    return n


def _procurar_cte_de_novo(cur, linhas, idx):
    """E-mails gravados sem CT-e (a carga ainda não estava no BI): achando, os anexos passam para o CT-e."""
    cur.execute("""SELECT gmail_id, b10, recebido_em, anexos FROM crm_email_reembolso
                    WHERE situacao = 'sem_cte' AND b10 IS NOT NULL AND recebido_em > now() - %s::interval""",
                (f'{DIAS_PROCURA_CTE} days',))
    n = 0
    for gid, b10, rec, uids in cur.fetchall():
        ctrc, _ = cte_da_carga(b10, _brt(rec).date().isoformat(), linhas, idx)
        if not ctrc:
            continue
        cur.execute("""UPDATE acomp_desc_anexo SET ctes = ARRAY[%s]::text[], cte = %s
                        WHERE uid = ANY(%s) AND excluido_em IS NULL""", (ctrc, ctrc, list(uids or [])))
        cur.execute("UPDATE crm_email_reembolso SET ctrc = %s, situacao = 'feito', processado_em = now() WHERE gmail_id = %s",
                    (ctrc, gid))
        n += 1
    return n


def ciclo(gmail, get_db, linhas_fn, salvar_anexo, ia_cliente=None, log=print, excluir_anexo=None):
    """Uma passada: e-mails novos (e os que falharam) → anexos + dados. `linhas_fn()` → (linhas da aba Descargas,
    índices dos CT-e) — lido só se houver pedido a gravar (é a consulta pesada ao BI)."""
    cx = caixa()
    q = '(' + ' OR '.join(f'subject:"{a}"' for a in ASSUNTOS) + f') after:{(desde() - timedelta(days=1)):%Y/%m/%d}'
    ids = gmail.ids(q)
    conn = get_db()
    try:
        with conn, conn.cursor() as cur:
            garantir_tabela(cur)
            cur.execute('SELECT gmail_id, situacao, tentativas FROM crm_email_reembolso WHERE gmail_id = ANY(%s)', (ids,))
            vistos = {r[0]: (r[1], r[2]) for r in cur.fetchall()}
            cur.execute("SELECT 1 FROM crm_email_reembolso WHERE situacao = 'sem_cte' AND recebido_em > now() - %s::interval LIMIT 1",
                        (f'{DIAS_PROCURA_CTE} days',))
            tem_sem_cte = cur.fetchone() is not None
    finally:
        conn.close()
    # o Gmail lista do mais novo para o mais velho: na ordem em que chegaram (o CANCELAR depois do pedido dele)
    fazer = [i for i in reversed(ids) if i not in vistos or (vistos[i][0] == 'erro' and vistos[i][1] < MAX_TENTATIVAS)]
    if not fazer and not tem_sem_cte:
        return {'novos': 0}
    cache = {}

    def base():
        if 'v' not in cache:
            cache['v'] = linhas_fn()
        return cache['v']

    feitos = {'novos': 0, 'pedido': 0, 'cancelar': 0, 'sem_cte': 0, 'erro': 0, 'cte_achado': 0}
    for mid in fazer:
        tent = (vistos.get(mid) or (None, 0))[1]
        m = {'id': mid}
        try:
            m = gmail.mensagem(mid)
            if _brt(m['recebido_em']).date() < desde():
                tipo, sit, k = tipo_do_assunto(m['cab'].get('subject')), 'ignorado', {}
            else:
                tipo = tipo_do_assunto(m['cab'].get('subject'))
                k = {'b10': (cd.cargas_b10(m['cab'].get('subject')) or [None])[0]}
                sit = 'ignorado'
                if tipo == 'cancelar':
                    sit = 'feito'
                elif tipo == 'pedido':
                    k = ler_pedido(m, ia_cliente)
                    linhas, idx = base()
                    dia = _brt(m['recebido_em']).date().isoformat()
                    ctrc, como = cte_da_carga(k['b10'], dia, linhas, idx) if k['b10'] else (None, None)
                    conn = get_db()
                    try:
                        with conn, conn.cursor() as cur:
                            k['anexos'] = anexar(cur, m, k['b10'], ctrc, k.pop('prints'), salvar_anexo)
                            k['ctrc'] = ctrc
                            sit = 'feito' if ctrc else 'sem_cte'
                            _gravar(cur, m, cx, tipo, sit, **k)
                            if excluir_anexo:   # pedido velho que só chegou agora, com o CANCELAR já gravado
                                cancelar_anteriores(cur, k['b10'], excluir_anexo)
                    finally:
                        conn.close()
                    log(f"📧 reembolso {k.get('b10')}: {len(k['anexos'])} anexos no CT-e {ctrc or '(ainda sem CT-e)'}"
                        f"{' (' + como + ')' if como else ''} · IA {k['ia_status']}"
                        + (f" · ocorrência {k['ocorrencia']}" if k.get('ocorrencia') else '')
                        + (f" · aprovado {k['aprovado']}" if k.get('aprovado') is not None else ''))
                    feitos['novos'] += 1
                    feitos['pedido'] += 1
                    feitos['sem_cte'] += 0 if ctrc else 1
                    continue
            conn = get_db()
            try:
                with conn, conn.cursor() as cur:
                    _gravar(cur, m, cx, tipo, sit, **k)
                    n_exc = cancelar_anteriores(cur, k.get('b10'), excluir_anexo)                         if tipo == 'cancelar' and sit == 'feito' and excluir_anexo else 0
            finally:
                conn.close()
            feitos['novos'] += 1
            if tipo == 'cancelar':
                feitos['cancelar'] += 1
                log(f"📧 reembolso {k.get('b10')}: CANCELAR recebido" + (f' — {n_exc} anexos do pedido cancelado saíram' if n_exc else ''))
        except Exception as e:
            feitos['erro'] += 1
            log(f'⚠️  e-mail de reembolso {mid}: {e}')
            try:
                conn = get_db()
                try:
                    with conn, conn.cursor() as cur:
                        _gravar(cur, m if m.get('cab') else {'id': mid, 'cab': {}}, cx,
                                tipo_do_assunto((m.get('cab') or {}).get('subject')), 'erro', erro=e, tentativas=tent + 1)
                finally:
                    conn.close()
            except Exception:
                pass
    if tem_sem_cte:
        try:
            linhas, idx = base()
            conn = get_db()
            try:
                with conn, conn.cursor() as cur:
                    feitos['cte_achado'] = _procurar_cte_de_novo(cur, linhas, idx)
            finally:
                conn.close()
        except Exception as e:
            log(f'⚠️  reembolso: procurar CT-e de novo falhou: {e}')
    return feitos


def loop(get_db, linhas_fn, salvar_anexo, excluir_anexo=None):
    """Thread do app. Nunca derruba o processo."""
    gmail = Gmail(credencial(), caixa())
    ia = None
    if ia_ligada():
        from openai import OpenAI
        ia = OpenAI(api_key=os.getenv('OPENAI_API_KEY'), timeout=60, max_retries=1)
    print(f'✅ Robô dos e-mails de reembolso LIGADO ({caixa().split("@")[0]}, desde {desde():%d/%m/%Y}, '
          f'IA {"ligada" if ia else "desligada"})')
    while True:
        try:
            r = ciclo(gmail, get_db, linhas_fn, salvar_anexo, ia, excluir_anexo=excluir_anexo)
            if r.get('novos') or r.get('cte_achado') or r.get('erro'):
                print(f'📧 reembolso: {r}')
        except Exception as e:
            print(f'⚠️  robô dos e-mails de reembolso: {e}')
        time.sleep(INTERVALO_SEG)


# ── Leitura para a aba Descargas ────────────────────────────────────────────────

def por_b10(cur, b10s):
    """{B10: o pedido de reembolso da carga} — o último pedido (formulário, ocorrência, aprovado, status da IA),
    se foi cancelado depois dele, e os uid dos anexos de todos os pedidos da carga."""
    b10s = sorted({b for b in b10s if b})
    if not b10s:
        return {}
    cur.execute("SELECT to_regclass('crm_email_reembolso')")
    if cur.fetchone()[0] is None:
        return {}
    cur.execute("""SELECT b10, tipo, recebido_em, formulario, ocorrencia, aprovado, solicitado, ia_status, anexos, ctrc,
                          assunto
                     FROM crm_email_reembolso
                    WHERE b10 = ANY(%s) AND tipo IN ('pedido', 'cancelar') AND situacao IN ('feito', 'sem_cte')
                    ORDER BY recebido_em""", (b10s,))
    out = {}
    for b, tipo, rec, form, oc, ap, so, st, uids, ctrc, assunto in cur.fetchall():
        r = out.setdefault(b, {'b10': b, 'anexos_uid': [], 'pedidos': 0, 'cancelado_em': None})
        quando = _brt(rec).strftime('%d/%m/%Y %H:%M') if rec else None
        if tipo == 'cancelar':
            r['cancelado_em'] = quando
            continue
        r.update(recebido_em=quando, formulario=form or {}, ocorrencia=oc, ia_status=st, ctrc_email=ctrc, especie=especie(assunto),
                 aprovado=float(ap) if ap is not None else None, solicitado=float(so) if so is not None else None,
                 cancelado_em=None)   # pedido depois do CANCELAR: vale o pedido
        r['pedidos'] += 1
        r['anexos_uid'] += [u for u in uids or [] if u not in r['anexos_uid']]
    return out


def anexos_por_uid(cur, uids):
    """{uid: anexo no formato da aba (acompanhamento._anexo_dict)} — os excluídos no Acompanhamento não voltam."""
    import acompanhamento as ac
    uids = sorted({u for u in uids if u})
    if not uids:
        return {}
    cur.execute("""SELECT uid, viagem, cte, nome, mime, bytes, descr, por,
                          to_char(em AT TIME ZONE 'America/Sao_Paulo', 'DD/MM/YY HH24:MI')
                     FROM acomp_desc_anexo WHERE uid = ANY(%s) AND excluido_em IS NULL""", (uids,))
    return {r[0]: ac._anexo_dict(r) for r in cur.fetchall()}


def na_linha(linhas, info, anexos):
    """Põe em cada linha da aba Descargas o pedido de reembolso da carga (`reembolso`, com os avisos) e junta aos
    anexos do CT-e os do e-mail — achados pela carga B10, não pelo CT-e: o CT-e da linha pode ter mudado (à mão)
    depois que o robô gravou. Muda as linhas no lugar."""
    for l in linhas:
        bs = [b for b in str(l.get('transporte') or '').replace(' ', '').split(',') if b]
        rs = [info[b] for b in bs if b in info]
        if not rs:
            continue
        r = rs[0]
        l['reembolso'] = {k: r.get(k) for k in ('b10', 'recebido_em', 'formulario', 'ocorrencia', 'aprovado',
                                                 'solicitado', 'ia_status', 'cancelado_em', 'pedidos', 'especie')}
        l['reembolso']['avisos'] = avisos(r, l.get('frete'))
        tem = {a['uid'] for a in l.get('anexos') or []}
        for x in rs:
            for u in x['anexos_uid']:
                if u in anexos and u not in tem:
                    l.setdefault('anexos', []).append(anexos[u])
                    tem.add(u)
    return linhas
