// ── Navegação lateral centralizada + gating por permissão de aba ──
// Fonte ÚNICA de verdade das abas do sistema. Cada página só declara um placeholder:
//   <span data-nav-menu data-nav-active="dre"></span>
// e este script monta a BARRA LATERAL com as abas que o usuário pode ver (admin enxerga
// todas por bypass). Aba nova aparece sozinha em todas as telas e no /inicio.
//
// Por que lateral (24/09/2026, trazida da VitrineTransporte): a barra de cima empilhava
// 19 botões em duas ou três linhas e comia ~120 px antes de qualquer conteúdo. A lateral é
// injetada como primeiro filho do <body> e empurra a página com `margin-left` — não
// `padding-left`, que apagaria o padding próprio de telas como o PGR. O `body` das telas não
// tem layout próprio (o espaçamento mora no `.dashboard`), então nenhuma precisou mudar.
//
// O CSS da barra também mora aqui, injetado, e não num .css à parte: são ~25 HTML e um
// <link> esquecido deixaria uma tela com a barra crua. As cores são as da própria Rizza
// (`--bg`, `--accent`… de cada tela), com o valor atual como reserva.
//
// FECHADA, ABRE AO PASSAR O MOUSE (17/12/2026): as pessoas esqueciam a barra aberta e ela espremia as tabelas. Agora é sempre
// uma faixa de ícones; com o mouse em cima (0,2 s) ela abre POR CIMA da página, sem empurrar nada. "Fixar menu" a deixa aberta
// e aí, sim, ela empurra — escolha de cada navegador (localStorage). Toque (celular, tablet): ☰ abre, tocar fora fecha; até
// 17/12 a tela estreita escondia o botão e não havia como ler os nomes. Fixar/soltar dispara `resize` (Leaflet, Chart.js).
// Aberta ou fechada, cada ícone fica no MESMO lugar: se andasse, a pessoa mirava num item e clicava noutro.
(function () {
  // Ordem canônica das abas. `page` = chave de permissão (paginas_permitidas);
  // `id` = identificador da aba ativa; `label` = emoji + texto (o /inicio separa os dois).
  var ABAS = [
    // Início não é aba concedível: é a porta de entrada, visível para quem está logado.
    // Fica na barra de todas as telas para haver caminho de volta ao menu.
    { id: 'inicio',        page: null,            href: '/inicio',            label: '🏠 Início', sempre: true, grupo: null },
    { id: 'auditoria',     page: 'auditoria',     href: '/',                  label: '⚡ Auditoria' },
    { id: 'embarques',     page: 'embarques',     href: '/embarques',         label: '🚚 Embarques' },
    { id: 'mapa',          page: 'embarques',     href: '/embarques/mapa',    label: '🗺️ Mapa' },
    // Ordens de coleta (SSW 157). Mesma permissão de Embarques: quem lança carga é quem
    // acompanha a ordem que a origina. Vive de `embarques_programacao`, que a fita alimenta.
    { id: 'ordens',        page: 'embarques',     href: '/embarques/ordens',  label: '📥 Coletas' },
    // Manifestos que saíram sem ordem de coleta (pedido do gerente, 06/10/26). Mesma
    // permissão das Coletas. 📭 é Emoji 1.0 (glifo no Windows 10).
    { id: 'semordem',      page: 'embarques',     href: '/embarques/sem-ordem', label: '📭 Sem ordem' },
    // Conformidade de SM com a regra da gerenciadora (08/10/26). Mesma permissão de Embarques.
    // 🛡 é Emoji 1.0 (glifo no Windows 10).
    { id: 'sm',            page: 'embarques',     href: '/embarques/sm',      label: '🛡 SM' },
    // Vencimento do checklist do rastreador (Insignia) dos cavalos da frota e agregados (30/12/26). Mesma
    // permissão de Embarques. ✅ é Emoji 1.0 (glifo no Windows 10); 🔧 já é da Manutenção.
    { id: 'checklist',     page: 'embarques',     href: '/embarques/checklist', label: '✅ Checklist cavalos' },
    // Torre de controle (25/09/26): o "agora" da operação num painel só — estoque, fluxo do
    // dia, frota, exceções. Mesma permissão de Embarques; painel igual para todos.
    { id: 'torre',         page: 'embarques',     href: '/embarques/torre',   label: '🛰️ Torre' },
    // Ficha da viagem (09/10/26): a viagem inteira numa página — vazio, carga, continuações,
    // documentos e, para quem tem a Auditoria, o resultado. Mesma permissão de Embarques.
    // 🛣 é Emoji 1.0 (glifo no Windows 10).
    { id: 'viagem',        page: 'embarques',     href: '/viagem',            label: '🛣️ Viagem' },
    // As fotos de canhoto que os motoristas mandam pelo celular (09/11/26). Aba própria: quem confere
    // canhoto (CRM, faturamento) nem sempre tem Embarques. 📷 é Emoji 1.0 (glifo no Windows 10).
    { id: 'canhotos',      page: 'canhotos',      href: '/canhotos',          label: '📷 Canhotos' },
    // A planilha TRACKING (26/11/26): a viagem com os CT-e dentro — agenda, saída, chegada e entrega do SSW,
    // o status e a confirmação da entrega com quem acompanha. 📍 é Emoji 1.0 (glifo no Windows 10).
    { id: 'acompanhamento', page: 'acompanhamento', href: '/acompanhamento',  label: '📍 Acompanhamento' },
    // Junto da família de rastreamento, não perto do DRE: é segurança
    // operacional, não financeiro.
    { id: 'pgr',           page: 'pgr',           href: '/pgr',               label: '🚦 PGR' },
    // O RH sobe o PDF do Onvio e os robôs cadastram nos benefícios: Flash, ponto, Hapvida, Odonto (24/11/26).
    // 👥 já é dos Acessos; 📋 do CIOT — 🆕 é Emoji 1.0 (glifo no Windows 10).
    { id: 'rh_admissoes',  page: 'rh_admissoes',  href: '/rh-admissoes',      label: '🆕 Admissões' },
    // Escala motorista × placa que o RH manda à empresa de controle de jornada.
    // ⏱ é bloco antigo (glifo no Windows 10), pela mesma razão do 🚛 abaixo.
    { id: 'jornada',       page: 'jornada',       href: '/jornada',           label: '⏱ Jornada' },
    // Conferência CTRB × manifesto × CIOT (pedido do diretor). 📋 é bloco antigo.
    { id: 'ciot',          page: 'ciot',          href: '/ciot',              label: '📋 CIOT' },
    { id: 'tarifas',       page: 'tarifas',       href: '/tarifas',           label: '🏷️ Tarifas' },
    { id: 'reuniao',       page: 'reuniao',       href: '/reuniao',           label: '🎙 Reunião' },
    { id: 'contratos',     page: 'contratos',     href: '/contratos',         label: '📝 Contratos' },
    { id: 'dre',           page: 'dre',           href: '/dre',               label: '📈 DRE' },
    // 12 meses à frente na régua do DRE. 🔭 é Emoji 1.0 (glifo no Windows 10).
    { id: 'projecao',      page: 'projecao',      href: '/projecao',          label: '🔭 Projeção' },
    { id: 'conhecimentos', page: 'conhecimentos', href: '/dre/conhecimentos', label: '📦 Conhecimentos' },
    { id: 'despesas',      page: 'despesas',      href: '/dre/despesas',      label: '💰 Despesas' },
    { id: 'faturamento',   page: 'faturamento',   href: '/faturamento',       label: '📊 Faturamento' },
    // Fecha a família financeira. A contadora externa recebe SÓ esta aba.
    { id: 'contabil',      page: 'contabil',      href: '/contabil',          label: '📒 Contábil' },
    // O extrato do banco (OFX) contra o que está lançado no SSW (456 + lotes do 477) (11/12/26).
    // 🏦 é Emoji 1.0 (glifo no Windows 10).
    { id: 'conciliacao',   page: 'conciliacao',   href: '/conciliacao',       label: '🏦 Conciliação Bancária' },
    // Os CT-e dos clientes que pagam por portal (Nestlé, Química Amparo, Unilever, Ambev): era
    // a planilha do CRM, que o faturamento seguia depois. 📄 é Emoji 1.0 (glifo no Windows 10).
    { id: 'crm_documentos', page: 'crm_documentos', href: '/crm-documentos', label: '📄 CRM - Documentos' },
    // O TXT que a planilha CNH da Nestlé exportava, montado do XML do CT-e (28/10/26). 📤 é Emoji 1.0.
    { id: 'cte_nestle',    page: 'cte_nestle',    href: '/cte-nestle',        label: '📤 Arquivo Nestlé' },
    // O faturamento e a cobrança numa tela só: CT-e sem fatura, o que não será faturado e as faturas
    // vencidas — as três planilhas da Laura (29/10/26). 💵 é Emoji 1.0 (glifo no Windows 10).
    { id: 'contas_receber', page: 'contas_receber', href: '/contas-receber',  label: '💵 Contas a Receber' },
    // Os CT-e de alguns clientes no layout da planilha da antecipação de títulos (21/12/26). 💸 é Emoji 1.0.
    { id: 'antecipacao',   page: 'antecipacao',   href: '/antecipacao',       label: '💸 Antecipação' },
    // A planilha de comissão de quem contrata frete de terceiro, conferida pelo CTRB (30/10/26).
    // 💰 já é das Despesas; 🧮 é Emoji 9 (sem glifo no Windows 10) — ✅ é Emoji 1.0.
    { id: 'comissoes',     page: 'comissoes',     href: '/comissoes',         label: '✅ Comissões' },
    // A planilha mensal dos autônomos PF/PJ para a MED Contadores, montada do 073/046/477 (11/11/26).
    // 📑 é Emoji 1.0 (glifo no Windows 10); 📒 já é da aba Contábil.
    { id: 'fechamento_autonomos', page: 'fechamento_autonomos', href: '/fechamento-autonomos', label: '📑 Fechamento Autônomos' },
    // A conferência antes de pagar o CTRB: trecho já pago, reemissão, estornos do banco (16/11/26).
    // 🔐 é Emoji 1.0 (glifo no Windows 10).
    { id: 'pagamentos_ctrb', page: 'pagamentos_ctrb', href: '/pagamentos-ctrb', label: '🔐 Pagamentos CTRB' },
    // 🚛 (carreta articulada) e não 🚚 (baú, que fica com Embarques): esta aba analisa
    // cavalo + carreta. Nada de 🛞/🛻 — são do Emoji 13/14 e o Windows 10 não tem o
    // glifo, sai quadradinho vazio. Emoji desta lista: só de blocos antigos.
    { id: 'veiculos',      page: 'veiculos',      href: '/veiculos',          label: '🚛 Veículos' },
    // km/L da frota pelo hodômetro do CAIS + cartão ValeCard (01/12/26). ⛽ é bloco antigo (glifo no Windows 10).
    { id: 'consumo',       page: 'consumo',       href: '/consumo',           label: '⛽ Consumo' },
    // Preço do diesel do CAIS pela nota do 477 + conferência das cobranças dos agregados no 455 (01/12/26).
    // 🛢 (U+1F6E2) é Unicode 7 / Emoji 1.0 (glifo no Windows 10).
    { id: 'cais',          page: 'cais',          href: '/cais',              label: '🛢 CAIS' },
    // O que o Fleetcon tem por veículo + conciliação nota a nota com o 477 (03/12/26). 🔧 é Emoji 1.0 (glifo no Windows 10).
    { id: 'manutencao',    page: 'manutencao',    href: '/manutencao',        label: '🔧 Manutenção' },
    // 🌱 e não ♻/🌍: é inventário de emissão, não reciclagem nem "planeta".
    // Emoji de bloco antigo, pela mesma razão do 🚛 acima (glifo no Windows 10).
    { id: 'verda',         page: 'verda',         href: '/verda',             label: '🌱 Verda' },
    { id: 'admin',         page: 'admin',         href: '/admin',             label: '⚙ Admin' },
    // Relatório de uso (/uso). Era tela escondida; desde 25/09/26 aparece no menu para quem é
    // role=admin — `page: 'admin'` faz o `podeVer` negar aos demais, e o servidor segue
    // protegendo a rota com admin_required (menu escondido nunca foi a proteção).
    { id: 'uso',           page: 'admin',         href: '/uso',               label: '👥 Acessos' },
    // Os SMS do SSW que liberam o IP no login (25/11/26): o celular de automação manda para cá.
    // Só admin (`page: 'admin'`); quem protege é o admin_required. 🔑 é Emoji 1.0 (glifo no Windows 10).
    { id: 'ssw_codigos',   page: 'admin',         href: '/ssw-codigos',       label: '🔑 Códigos SSW' }
  ];

  // Grupos da barra E dos cards do /inicio — uma lista só, para os dois não divergirem
  // no dia em que alguém mover uma aba de grupo.
  var GRUPOS = [
    { nome: 'Operação',   abas: ['torre', 'acompanhamento', 'viagem', 'canhotos', 'embarques', 'ordens', 'semordem', 'sm', 'checklist', 'mapa', 'pgr', 'jornada', 'ciot', 'veiculos', 'consumo', 'cais', 'manutencao', 'verda'] },
    { nome: 'RH',         abas: ['rh_admissoes'] },
    { nome: 'Comercial',  abas: ['tarifas', 'faturamento', 'contratos'] },
    { nome: 'Financeiro', abas: ['auditoria', 'dre', 'projecao', 'despesas', 'conhecimentos', 'contabil', 'conciliacao', 'contas_receber', 'antecipacao', 'comissoes', 'pagamentos_ctrb', 'fechamento_autonomos', 'crm_documentos', 'cte_nestle'] },
    { nome: 'Sistema',    abas: ['reuniao', 'admin', 'uso', 'ssw_codigos'] }
  ];

  // Para que serve cada tela e outras palavras por que a procuram (sem acento). Alimenta a busca do menu e o /inicio.
  // Tela nova: uma linha aqui, senão ela só é achada pelo nome.
  var DESCRICOES = {
    torre: ['O agora da operação num painel só: estoque, fluxo do dia, frota e exceções.', 'controle painel patio livre parado'],
    acompanhamento: ['Cada viagem com os CT-e dentro: agenda, saída, chegada e entrega pelo SSW, e o status de quem acompanha.', 'tracking entrega agenda status descarga pallet palete'],
    viagem: ['A viagem inteira numa página: vazio, carga, documentos e, para quem tem a Auditoria, o resultado.', 'ficha margem km'],
    canhotos: ['As fotos de canhoto da NF e do CT-e que os motoristas mandam pelo celular, e o que ainda falta.', 'comprovante foto entrega'],
    embarques: ['Lançamento de cargas, relatório filtrável e histórico de alterações.', 'carga manifesto lancar programacao'],
    ordens: ['Ordens de coleta do SSW: o que foi comandado, o que já virou carga e o que venceu sem documento.', 'ordem 157'],
    semordem: ['Manifestos emitidos sem ordem de coleta no SSW: Frota, Agregado e Terceiro.', 'manifesto coleta'],
    sm: ['Conformidade das SM com a regra da gerenciadora de risco.', 'solicitacao monitoramento gerenciadora risco insignia'],
    checklist: ['Vencimento do checklist do rastreador dos cavalos da frota e dos agregados.', 'insignia rastreador vencido'],
    mapa: ['Posição dos veículos em tempo real e trajeto de cada carga.', 'rastreamento gps posicao localizacao'],
    pgr: ['Excesso de velocidade: placas acima de 95 km/h, com situação de carga.', 'velocidade risco motorista'],
    jornada: ['Em que placa cada motorista frota esteve no período, pronta para a empresa de controle de jornada.', 'motorista escala placa'],
    ciot: ['CTRB sem CIOT, CTRB sem manifesto e manifesto sem CTRB, conferidos a cada atualização.', 'ctrb manifesto antt'],
    veiculos: ['Receita e custo por cavalo, carreta, motorista ou proprietário.', 'placa caminhao custo km'],
    consumo: ['km/L de cada veículo da frota contra ele mesmo, diesel acima do normal e o que conferir na bomba.', 'diesel combustivel abastecimento media'],
    cais: ['Preço do diesel do CAIS pela nota e conferência das cobranças dos agregados.', 'diesel combustivel bomba tanque abastecimento'],
    manutencao: ['O que o Fleetcon tem por veículo, conciliado nota a nota com o 477.', 'fleetcon oficina peca pneu'],
    verda: ['Inventário de CO₂e enviado à Verda: emissão por viagem, consumo aplicado e o que travou.', 'co2 carbono emissao ambiental'],
    rh_admissoes: ['O PDF do Onvio conferido e cadastrado pelos robôs em Flash, ponto, Hapvida e Odonto.', 'rh funcionario beneficio contratacao'],
    tarifas: ['Tabela de fretes em cascata e simulador, com comparativo de rotas.', 'frete tabela preco rota icms simulador'],
    faturamento: ['Matriz tomador × mês, com filtro de rota e nº de cargas.', 'cliente tomador receita'],
    contratos: ['Emissão de contrato TAC Agregado a partir dos documentos.', 'tac agregado'],
    auditoria: ['Receita por viagem com KPIs, filtros e exportação. Abre no mês corrente.', 'margem ctrb resultado'],
    dre: ['Demonstração do resultado com gráficos analíticos e chat financeiro.', 'resultado lucro ebitda demonstracao'],
    projecao: ['DRE dos próximos 12 meses, com faixa de incerteza e o erro medido no passado.', 'futuro previsao'],
    despesas: ['Auditoria de despesas com filtro por coluna e exportação.', '477 gasto custo lancamento competencia'],
    conhecimentos: ['Auditoria dos CTe emitidos, com filtro por coluna e exportação.', 'cte 455 ct-e'],
    contabil: ['Base contábil do SSW: posição por banco, extrato, faturamento e ACNI.', 'contabilidade dominio 456 441 571'],
    conciliacao: ['O extrato do banco (OFX) contra o que está lançado no SSW.', 'ofx extrato banco sicoob'],
    contas_receber: ['CT-e a faturar, o que não será faturado e a cobrança das faturas vencidas, numa fila só.', 'cobranca fatura vencida boleto cliente'],
    antecipacao: ['Os CT-e dos clientes da antecipação de títulos, prontos na planilha que vai para a antecipação.', 'titulo recebivel'],
    comissoes: ['A planilha de comissão do frete de terceiro conferida pelo CTRB, com o fechamento aprovado.', 'comissao terceiro'],
    pagamentos_ctrb: ['Antes de pagar o CTRB: o trecho já foi pago? Reemissão, frota, estornos do banco e o dossiê de cada CTRB.', 'saldo adiantamento agregado carreteiro 475 476 calendario'],
    fechamento_autonomos: ['A planilha mensal dos autônomos PF e PJ para a contabilidade: contratos, PIS, CNAE, pedágio e RPA.', 'rpa inss contabilidade'],
    crm_documentos: ['Os CT-e de Nestlé, Química Amparo, Unilever e Ambev: etapa no portal, fatura e pagamento.', 'ype portal fatura'],
    cte_nestle: ['O TXT do portal da Nestlé a partir do XML do CT-e, com o valor de cada nota buscado sozinho.', 'txt xml portal'],
    reuniao: ['Ata de reunião a partir de áudio, com identificação de falantes.', 'ata audio transcricao'],
    admin: ['Usuários, papéis e permissão de acesso por aba.', 'usuario senha permissao'],
    uso: ['Quem usa a ferramenta, com que frequência e em quais telas.', 'uso log usuario'],
    ssw_codigos: ['Os códigos por SMS que liberam o login do SSW.', 'sms login']
  };

  var CHAVE_FIXADA = 'rizza.nav.fixada';      // a antiga 'rizza.nav.recolhida' não vale mais: todos começam fechados
  var CHAVE_CLIQUE = 'rizza.nav.clicou';      // sessionStorage: veio de um clique no menu, com o mouse ainda em cima dele
  var ESPERA_ABRIR = 180, ESPERA_FECHAR = 280;

  var CSS = [
    // --nav-w = o espaço que a página reserva; a barra aberta por cima é mais larga que ele.
    ':root { --nav-aberta: 232px; --nav-faixa: 60px; --nav-pad: 12px; --nav-w: var(--nav-faixa); }',
    'html.nav-fixada { --nav-w: var(--nav-aberta); }',
    // O fundo do <html> cobre a faixa da margem enquanto a barra anima.
    'html.com-nav { background: var(--bg, #0a0e17); }',
    'body.tem-sidebar { margin-left: var(--nav-w); transition: margin-left .18s ease; }',
    '.side-nav { position: fixed; top: 0; left: 0; bottom: 0; width: var(--nav-aberta);',
    '  box-sizing: border-box; background: var(--nav-bg); border-right: 1px solid var(--border, #1e293b);',
    '  padding: 14px var(--nav-pad) 12px; display: flex; flex-direction: column; gap: 2px;',
    '  overflow-y: auto; overflow-x: hidden; z-index: 900; transition: width .18s ease;',
    "  font-family: 'DM Sans', -apple-system, 'Segoe UI', Roboto, sans-serif; }",
    // por cima dos botões do Leaflet (z-index 1000) e das barras das telas
    'html.nav-aberta .side-nav { z-index: 1200; box-shadow: 8px 0 28px rgba(0,0,0,.45); }',
    '.nav-veu { position: fixed; inset: 0; z-index: 1190; background: rgba(0,0,0,.5); }',
    '.side-nav { scrollbar-width: none; }',
    '.side-nav::-webkit-scrollbar { width: 0; }',
    '.side-nav .topo { flex: none; height: 112px; box-sizing: border-box; display: flex; flex-direction: column; justify-content: space-between; padding: 0 0 12px; }',
    '.side-nav .marca { display: flex; align-items: center; gap: 10px; text-decoration: none; color: var(--text, #e2e8f0); min-width: 0; }',
    // Aberta: o logo inteiro (mapa + RIZZA LOG). Recolhida: só o mapa, que funciona sozinho.
    '.side-nav .marca .logo-mapa { display: none; width: 38px; height: auto; }',
    '.side-nav .marca .texto { display: flex; flex-direction: column; gap: 2px; }',
    '.side-nav .marca .logo-full { display: block; width: 158px; height: auto; }',
    // "Analytics" alinhado ao R de RIZZA (o R começa em 1/3 da largura do logo).
    '.side-nav .marca .sub { font-size: 9px; color: var(--text-dim, #94a3b8); letter-spacing: 2.2px; text-transform: uppercase;',
    '  white-space: nowrap; padding-left: 53px; }',
    '.side-nav .recolher { align-self: flex-start; flex: none; box-sizing: border-box; height: 28px; min-width: 36px; border-radius: 7px; cursor: pointer; white-space: nowrap;',
    '  background: transparent; border: 1px solid var(--border, #1e293b); color: var(--text-dim, #94a3b8);',
    "  font: 500 11.5px 'DM Sans', -apple-system, 'Segoe UI', Roboto, sans-serif; display: flex; align-items: center; gap: 7px; padding: 0 10px; }",
    '.side-nav .recolher:hover { border-color: var(--accent, #38bdf8); color: var(--accent, #38bdf8); }',
    // Busca: mesma altura aberta e fechada (ícone no lugar), e presa no alto enquanto a lista rola.
    '.side-nav .nav-busca { flex: none; position: sticky; top: 0; z-index: 1; height: 42px; box-sizing: border-box; padding: 0 0 6px; background: var(--nav-bg); }',
    '.side-nav .nav-busca label { display: flex; align-items: center; height: 36px; box-sizing: border-box; margin: 0; padding: 0; border: 1px solid var(--border, #1e293b); border-radius: 8px; cursor: text; color: var(--text-dim, #94a3b8); }',
    '.side-nav .nav-busca label:focus-within { border-color: var(--accent, #38bdf8); }',
    '.side-nav .nav-busca svg { flex: none; width: 16px; height: 16px; margin: 0 9px; }',
    '.side-nav .nav-busca input[type=text] { flex: 1; width: 100%; min-width: 0; height: 100%; margin: 0; padding: 0 8px 0 0; border: 0; outline: 0; box-shadow: none; background: none;',
    "  color: var(--text, #e2e8f0); font: 500 13.5px 'DM Sans', -apple-system, 'Segoe UI', Roboto, sans-serif; }",
    '.side-nav .nav-busca input[type=text]::placeholder { color: var(--text-dim, #94a3b8); opacity: 1; }',
    '.side-nav .fora { display: none !important; }',
    '.side-nav a.item.mira { background: var(--surface2, #1a2235); color: var(--text, #e2e8f0); }',
    '.side-nav .nada { flex: none; padding: 10px 8px; font-size: 12.5px; line-height: 1.45; color: var(--text-dim, #94a3b8); }',
    '.side-nav .grupo { flex: none; height: 28px; box-sizing: border-box; font-size: 9.5px; text-transform: uppercase; letter-spacing: 1px; color: var(--text-faint);',
    '  padding: 13px 8px 0; white-space: nowrap; overflow: hidden; line-height: 1; }',
    '.side-nav a.item { display: flex; align-items: center; gap: 10px; padding: 7px 8px; border-radius: 8px; flex: none;',
    '  color: var(--text-dim, #94a3b8); font-size: 13.5px; font-weight: 500; text-decoration: none;',
    '  white-space: nowrap; transition: background .15s, color .15s; }',
    '.side-nav a.item .ic { width: 20px; text-align: center; font-size: 14px; flex-shrink: 0; }',
    '.side-nav a.item:hover { background: var(--surface, #111827); color: var(--text, #e2e8f0); }',
    '.side-nav a.item.ativo { background: rgba(var(--accent-rgb),.12); color: var(--accent, #38bdf8);',
    '  box-shadow: inset 2px 0 0 var(--accent, #38bdf8); }',
    '.side-nav .espaco { flex: 1; min-height: 12px; }',
    '.side-nav .rodape { border-top: 1px solid var(--border, #1e293b); padding-top: 10px; display: flex; flex-direction: column; gap: 6px; }',
    '.side-nav .rodape .papel { font-size: 9.5px; text-transform: uppercase; letter-spacing: .6px; color: var(--accent, #38bdf8); font-weight: 600; white-space: nowrap; }',
    '.side-nav .rodape .quem { font-size: 12.5px; color: var(--text-dim, #94a3b8); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }',
    '.side-nav .rodape a.sair { font-size: 12px; color: var(--text-faint); text-decoration: none; padding: 4px 0; white-space: nowrap; }',
    '.side-nav .rodape a.sair:hover { color: var(--red, #f87171); }',
    // Troca claro/escuro: mostra o que o clique VAI fazer.
    '.side-nav .rodape .linha { display: flex; align-items: center; justify-content: space-between; gap: 8px; }',
    '.side-nav .tema-btn { display: inline-flex; align-items: center; gap: 5px; cursor: pointer; background: transparent;',
    '  border: 1px solid var(--border, #1e293b); color: var(--text-dim, #94a3b8); border-radius: 7px;',
    "  padding: 3px 8px; font: 500 11.5px 'DM Sans', -apple-system, 'Segoe UI', Roboto, sans-serif; white-space: nowrap; }",
    '.side-nav .tema-btn:hover { border-color: var(--accent, #38bdf8); color: var(--accent, #38bdf8); }',
    // Recolhida: some o texto, não a navegação. Só largura e texto mudam — altura de nada (ver o topo do arquivo).
    'html.nav-recolhida .side-nav { width: var(--nav-faixa); }',
    'html.nav-recolhida .side-nav .marca .texto, html.nav-recolhida .side-nav .recolher .txt,',
    'html.nav-recolhida .side-nav a.item .rotulo, html.nav-recolhida .side-nav .rodape .quem,',
    'html.nav-recolhida .side-nav .rodape .papel { display: none; }',
    'html.nav-recolhida .side-nav .nav-busca label { cursor: pointer; border-color: transparent; }',
    'html.nav-recolhida .side-nav .nav-busca input[type=text] { opacity: 0; cursor: pointer; padding: 0; }',
    'html.nav-recolhida .side-nav .marca .logo-mapa { display: block; margin: 0 -1px; }',
    'html.nav-recolhida .side-nav .recolher { justify-content: center; padding: 0; width: 36px; font-size: 15px; }',
    // o título do grupo vira uma linha, na mesma altura
    'html.nav-recolhida .side-nav .grupo { color: transparent; background: linear-gradient(var(--border, #1e293b), var(--border, #1e293b)) center 16px / 70% 1px no-repeat; }',
    // "Sair" fica embaixo nos dois estados: com o tema ali, abrir o menu punha o Sair debaixo do clique
    'html.nav-recolhida .side-nav .rodape .linha { flex-direction: column-reverse; align-items: center; }',
    'html.nav-recolhida .side-nav .tema-btn .rotulo { display: none; }',
    '@media (max-width: 900px) { :root { --nav-faixa: 56px; --nav-pad: 10px; } }',
    // iPhone dá zoom na página ao focar campo com letra menor que 16px
    '@media (hover: none) { .side-nav .nav-busca input[type=text] { font-size: 16px; } }'
  ].join('\n');

  function lerFixada() {
    try { return window.localStorage.getItem(CHAVE_FIXADA) === '1'; } catch (e) { return false; }
  }
  function gravarFixada(v) {
    try { window.localStorage.setItem(CHAVE_FIXADA, v ? '1' : '0'); } catch (e) {}
  }

  function podeVer(aba, me) {
    if (aba.sempre) return true;             // Início: quem está logado enxerga
    if (me.role === 'admin') return true;    // admin vê tudo (bypass)
    if (aba.page === 'admin') return false;  // Admin é exclusivo de role=admin
    return (me.paginas_permitidas || []).indexOf(aba.page) !== -1;
  }

  function porId(id) {
    for (var i = 0; i < ABAS.length; i++) if (ABAS[i].id === id) return ABAS[i];
    return null;
  }

  // '🗺️ Mapa' → ['🗺️', 'Mapa']: o emoji vira o ícone da faixa recolhida.
  function partes(label) {
    var i = label.indexOf(' ');
    return i < 0 ? ['·', label] : [label.slice(0, i), label.slice(i + 1)];
  }

  // ── Busca de tela ── Usada pelo menu e pelo /inicio. Toda palavra digitada tem de bater; o nome vale mais que as outras
  // palavras, que valem mais que a descrição. Sem acento e sem maiúscula. Devolve as abas da mais provável para a menos.
  function semAcento(s) {      // e 'CT-e'/'NF-e' viram uma palavra só, como as pessoas digitam
    return String(s || '').normalize('NFD').replace(/[\u0300-\u036f]/g, '').toLowerCase().replace(/\b(ct|nf)-e\b/g, '$1e');
  }
  function grupoDe(id) {
    for (var i = 0; i < GRUPOS.length; i++) if (GRUPOS[i].abas.indexOf(id) !== -1) return GRUPOS[i].nome;
    return '';
  }
  function comecaPalavra(texto, p) { return (' ' + texto.replace(/[^a-z0-9]+/g, ' ')).indexOf(' ' + p) !== -1; }
  function buscar(texto, me) {
    var ps = semAcento(texto).split(/[^a-z0-9]+/).filter(Boolean);
    if (!ps.length) return [];
    var achou = [];
    ABAS.forEach(function (a, ordem) {
      if (!podeVer(a, me)) return;
      var d = DESCRICOES[a.id] || ['', ''], nome = semAcento(partes(a.label)[1]), soma = 0;
      for (var i = 0; i < ps.length; i++) {
        var p = ps[i], v = nome.indexOf(p) === 0 ? 0 : comecaPalavra(nome, p) ? 1 : nome.indexOf(p) !== -1 ? 3
          : comecaPalavra(semAcento(d[1]), p) ? 4 : comecaPalavra(semAcento(d[0] + ' ' + grupoDe(a.id)), p) ? 6 : -1;
        if (v < 0) return;
        soma += v;
      }
      achou.push({ aba: a, soma: soma, ordem: ordem });
    });
    achou.sort(function (x, y) { return x.soma - y.soma || x.ordem - y.ordem; });
    return achou.map(function (x) { return x.aba; });
  }

  function criarBusca(nav, me) {
    var cx = document.createElement('div');
    cx.className = 'nav-busca';     // com prefixo: há telas com .busca própria
    cx.innerHTML = '<label title="Buscar tela (Ctrl+K)"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" aria-hidden="true">' +
      '<circle cx="11" cy="11" r="7"/><path d="M20 20l-4-4"/></svg>' +
      '<input type="text" placeholder="Buscar tela" aria-label="Buscar tela" autocomplete="off" spellcheck="false"></label>';
    var campo = cx.querySelector('input'), mira = null;

    function itens() { return Array.prototype.slice.call(nav.querySelectorAll('a.item')); }
    function mirar(a) {
      if (mira) mira.classList.remove('mira');
      mira = a || null;
      if (mira) { mira.classList.add('mira'); mira.scrollIntoView({ block: 'nearest' }); }
    }
    function filtrar() {
      var texto = campo.value.trim(), achou = texto ? buscar(texto, me) : null, primeiro = null;
      var hrefs = achou && achou.map(function (a) { return a.href; });
      itens().forEach(function (a) {
        var h = a.getAttribute('href');
        a.classList.toggle('fora', !!hrefs && hrefs.indexOf(h) === -1);
        if (hrefs && h === hrefs[0]) primeiro = a;
      });
      // título de grupo sem nenhum item à vista também sai
      Array.prototype.forEach.call(nav.querySelectorAll('.grupo'), function (g) {
        var e = g.nextElementSibling, tem = false;
        while (e && e.classList.contains('item')) { if (!e.classList.contains('fora')) tem = true; e = e.nextElementSibling; }
        g.classList.toggle('fora', !tem);
      });
      var nada = nav.querySelector('.nada');
      if (achou && !achou.length) {
        if (!nada) {
          nada = document.createElement('div');
          nada.className = 'nada';
          nada.setAttribute('role', 'status');
          nav.insertBefore(nada, nav.querySelector('.espaco'));
        }
        nada.textContent = 'Nenhuma tela com “' + texto + '”.';
      } else if (nada) nada.parentNode.removeChild(nada);
      nav.scrollTop = 0;
      mirar(primeiro);
    }
    campo.addEventListener('input', filtrar);
    campo.addEventListener('keydown', function (ev) {
      if ((ev.ctrlKey || ev.metaKey) && String(ev.key).toLowerCase() === 'k') return;   // o atalho é tratado no document
      ev.stopPropagation();      // as telas têm atalhos próprios (Enter, "/", Ctrl+Z) escutando no document
      if (ev.key === 'Enter') { ev.preventDefault(); if (mira) mira.click(); return; }
      if (ev.key === 'Escape') { if (campo.value) { campo.value = ''; filtrar(); } else { campo.blur(); abrir(false); } return; }
      if (ev.key !== 'ArrowDown' && ev.key !== 'ArrowUp') return;
      ev.preventDefault();
      var v = itens().filter(function (a) { return !a.classList.contains('fora'); }), i = v.indexOf(mira);
      if (v.length) mirar(v[ev.key === 'ArrowDown' ? Math.min(i + 1, v.length - 1) : Math.max(i - 1, 0)]);
    });
    E.limparBusca = function () {
      if (document.activeElement === campo) campo.blur();
      if (campo.value || mira) { campo.value = ''; filtrar(); }
    };
    E.buscando = function () { return document.activeElement === campo; };
    E.irParaBusca = function () { abrir(true); campo.focus(); campo.select(); };
    return cx;
  }

  function criarItem(aba, ativo) {
    var p = partes(aba.label);
    var a = document.createElement('a');
    a.className = 'item' + (ativo ? ' ativo' : '');
    a.href = aba.href;
    a.title = p[1];
    if (aba.page) a.setAttribute('data-page', aba.page);
    var ic = document.createElement('span');
    ic.className = 'ic';
    ic.textContent = p[0];
    var tx = document.createElement('span');
    tx.className = 'rotulo';
    tx.textContent = p[1];
    a.appendChild(ic);
    a.appendChild(tx);
    return a;
  }

  function injetarCss() {
    if (document.getElementById('nav-side-css')) return;
    var st = document.createElement('style');
    st.id = 'nav-side-css';
    st.textContent = CSS;
    document.head.appendChild(st);
  }

  // Estado: FIXADA (empurra a página) ou faixa, que pode estar ABERTA por cima. Tela estreita nunca fixa: não sobra página.
  var raiz = document.documentElement, estreita = window.matchMedia('(max-width: 900px)');
  var E = { aberta: false, abriuEm: 0, espera: null, ignorar: false };

  function fixada() { return lerFixada() && !estreita.matches; }

  function aplicar() {
    var fix = fixada();
    if (fix) E.aberta = false;
    raiz.classList.toggle('nav-fixada', fix);
    raiz.classList.toggle('nav-aberta', E.aberta);
    raiz.classList.toggle('nav-recolhida', !fix && !E.aberta);
    var b = document.querySelector('.side-nav .recolher');
    if (b) {
      var fecha = E.aberta && E.toque;
      b.firstChild.textContent = fix ? '«' : fecha ? '✕' : E.aberta ? '📌' : '☰';
      b.lastChild.textContent = fix ? 'Soltar menu' : fecha ? 'Fechar' : 'Fixar menu';
      b.title = fix ? 'Deixar só os ícones; o menu abre ao passar o mouse' : fecha ? 'Fechar o menu' : E.aberta ? 'Deixar o menu sempre aberto' : 'Abrir o menu';
      b.setAttribute('aria-label', b.title);
      b.setAttribute('aria-expanded', fix || E.aberta ? 'true' : 'false');
    }
    var veu = document.querySelector('.nav-veu');
    if (E.aberta && E.toque && !veu) {
      veu = document.createElement('div');
      veu.className = 'nav-veu';
      veu.addEventListener('click', function () { abrir(false); });
      document.body.appendChild(veu);
    } else if (veu && !(E.aberta && E.toque)) veu.parentNode.removeChild(veu);
  }

  function abrir(v, toque) {
    clearTimeout(E.espera);
    if (fixada() || E.aberta === v) return;
    E.aberta = v; E.toque = !!toque; E.abriuEm = Date.now();
    if (!v && E.limparBusca) E.limparBusca();
    aplicar();
  }

  function fixar(v) {
    gravarFixada(v);
    E.aberta = false;
    aplicar();
    // Mapa (Leaflet) e gráficos (Chart.js) só recalculam a largura no resize da janela.
    window.dispatchEvent(new Event('resize'));
    setTimeout(function () { window.dispatchEvent(new Event('resize')); }, 220);
  }

  function ligarMouse(nav, btn) {
    var toque = false;                                    // o último contato foi com o dedo?
    nav.addEventListener('pointerdown', function (ev) { toque = ev.pointerType !== 'mouse'; }, true);
    nav.addEventListener('pointerenter', function (ev) {
      if (ev.pointerType !== 'mouse' || E.ignorar) return;
      clearTimeout(E.espera);
      E.espera = setTimeout(function () { abrir(true); }, ESPERA_ABRIR);
    });
    nav.addEventListener('pointerleave', function (ev) {
      if (ev.pointerType !== 'mouse') return;
      E.ignorar = false;
      clearTimeout(E.espera);
      if (E.buscando()) return;      // digitando com o mouse fora: fecha no clique fora, no Esc ou ao abrir a tela
      E.espera = setTimeout(function () { abrir(false); }, ESPERA_FECHAR);
    });
    btn.addEventListener('click', function () {
      if (fixada()) return fixar(false);
      if (!E.aberta) return abrir(true, toque || estreita.matches);
      if (E.toque) return abrir(false);
      // quem mirou no ☰ e clicou com o menu acabando de abrir queria abrir, não fixar
      if (Date.now() - E.abriuEm > 600) fixar(true);
    });
    // teclado: o Tab entra no menu e ele abre; sai, fecha
    nav.addEventListener('focusin', function (ev) { if (ev.target.matches(':focus-visible') && !toque) abrir(true); });
    nav.addEventListener('focusout', function (ev) { if (!E.toque && ev.relatedTarget && !nav.contains(ev.relatedTarget)) abrir(false); });
    document.addEventListener('keydown', function (ev) {
      if (ev.key === 'Escape' && E.aberta) abrir(false);
      if ((ev.ctrlKey || ev.metaKey) && !ev.shiftKey && !ev.altKey && String(ev.key).toLowerCase() === 'k') { ev.preventDefault(); E.irParaBusca(); }
    });
    // a lupa na faixa fechada: abre já no campo, com mouse ou dedo
    nav.querySelector('.nav-busca').addEventListener('click', function () {
      if (!E.aberta) abrir(true, toque || estreita.matches);
      nav.querySelector('.nav-busca input').focus();
    });
    document.addEventListener('pointerdown', function (ev) { if (E.aberta && !E.toque && !nav.contains(ev.target)) abrir(false); }, true);
    // clicou num item: a tela nova nasce com o mouse ainda em cima da faixa, e o menu abriria de novo por cima dela
    nav.addEventListener('click', function (ev) {
      if (ev.target.closest('a[href]')) try { sessionStorage.setItem(CHAVE_CLIQUE, String(Date.now())); } catch (e) {}
    });
    try {
      var t = +sessionStorage.getItem(CHAVE_CLIQUE); sessionStorage.removeItem(CHAVE_CLIQUE);
      if (t && Date.now() - t < 15000) { E.ignorar = true; setTimeout(function () { E.ignorar = false; }, 2500); }
    } catch (e) {}
    var mudou = function () { E.aberta = false; aplicar(); };
    if (estreita.addEventListener) estreita.addEventListener('change', mudou); else estreita.addListener(mudou);
  }

  function montarMenu(me) {
    var ph = document.querySelector('[data-nav-menu]');
    if (!ph || document.querySelector('.side-nav')) return;
    var ativo = ph.getAttribute('data-nav-active') || '';

    injetarCss();

    var nav = document.createElement('aside');
    nav.className = 'side-nav';

    var topo = document.createElement('div');
    topo.className = 'topo';
    var marca = document.createElement('a');
    marca.className = 'marca';
    marca.href = '/inicio';
    marca.title = 'Início';
    marca.innerHTML =
      '<img class="logo-mapa" src="/marca/rizza-mapa.svg" alt="Rizza Log">' +
      '<span class="texto"><img class="logo-full" src="/marca/rizza-logo.svg" alt="Rizza Log">' +
      '<span class="sub">Analytics</span></span>';
    var btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'recolher';
    btn.appendChild(document.createElement('span'));
    var txt = document.createElement('span');
    txt.className = 'txt';
    btn.appendChild(txt);
    topo.appendChild(marca);
    topo.appendChild(btn);
    nav.appendChild(topo);
    nav.appendChild(criarBusca(nav, me));

    var inicio = porId('inicio');
    if (inicio) nav.appendChild(criarItem(inicio, ativo === 'inicio'));

    GRUPOS.forEach(function (g) {
      var itens = g.abas.map(porId).filter(function (a) { return a && podeVer(a, me); });
      if (!itens.length) return;              // grupo sem aba liberada não vira título órfão
      var t = document.createElement('div');
      t.className = 'grupo';
      t.textContent = g.nome;
      nav.appendChild(t);
      itens.forEach(function (a) { nav.appendChild(criarItem(a, a.id === ativo)); });
    });

    var esp = document.createElement('div');
    esp.className = 'espaco';
    nav.appendChild(esp);

    var rod = document.createElement('div');
    rod.className = 'rodape';
    var papel = document.createElement('span');
    papel.className = 'papel';
    papel.textContent = me.role === 'admin' ? '● Administrador' : '● Consulta';
    var quem = document.createElement('span');
    quem.className = 'quem';
    quem.textContent = me.nome || me.email || '';
    quem.title = quem.textContent;
    var sair = document.createElement('a');
    sair.className = 'sair';
    sair.href = '/logout';
    sair.title = 'Sair';
    sair.textContent = '↪ Sair';
    rod.appendChild(papel);
    rod.appendChild(quem);
    var linha = document.createElement('div');
    linha.className = 'linha';
    linha.appendChild(sair);
    if (window.Tema) linha.appendChild(botaoTema());
    rod.appendChild(linha);
    nav.appendChild(rod);

    document.body.insertBefore(nav, document.body.firstChild);
    aplicar();
    ligarMouse(nav, btn);
    document.documentElement.classList.add('com-nav');
    document.body.classList.add('tem-sidebar');
    // Todos os placeholders somem (algumas telas antigas declaravam mais de um).
    document.querySelectorAll('[data-nav-menu]').forEach(function (el) {
      el.parentNode.removeChild(el);
    });

    // O "Sair" que cada tela tinha no topo vira repetição: a lateral tem o seu. Esconder é
    // melhor que apagar — a página segue funcionando sozinha se a lateral não montar.
    document.querySelectorAll('a[href="/logout"]').forEach(function (el) {
      if (!nav.contains(el)) el.style.display = 'none';
    });
    // A página mudou de largura depois do primeiro desenho (mapa, gráficos).
    window.dispatchEvent(new Event('resize'));
  }

  // ── Tema claro/escuro (tema.js) ── O padrão é o escuro; o claro é escolha de cada pessoa.
  // Guarda nos dois lugares: localStorage (a próxima tela já nasce no tom certo, sem piscar) e
  // banco (segue a pessoa em outra máquina). Quando discordam, vale o banco — ver iniciar().
  function rotularTema(b) {
    var claro = Tema.atual() === 'claro';
    b.innerHTML = '<span class="ic">' + (claro ? '🌙' : '☀️') + '</span><span class="rotulo">' + (claro ? 'Escuro' : 'Claro') + '</span>';
    b.title = claro ? 'Mudar para o tema escuro' : 'Mudar para o tema claro';
  }
  function botaoTema() {
    var b = document.createElement('button');
    b.type = 'button';
    b.className = 'tema-btn';
    rotularTema(b);
    b.addEventListener('click', function () {
      var novo = Tema.atual() === 'claro' ? 'escuro' : 'claro';
      Tema.aplicar(novo);
      fetch('/api/me/tema', { method: 'PUT', credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ tema: novo }) })
        .catch(function () {});
    });
    window.addEventListener('tema', function () { rotularTema(b); });
    return b;
  }

  // Compat: esconde quaisquer links [data-page] hardcoded que sobrem numa página
  // (ex.: atalhos contextuais) quando o usuário não tem a permissão.
  function aplicarPermissoesAbas(me) {
    if (!me) return;
    var isAdmin = me.role === 'admin';
    var perms = me.paginas_permitidas || [];
    document.querySelectorAll('[data-page]').forEach(function (el) {
      var key = el.getAttribute('data-page');
      var ok = isAdmin || perms.indexOf(key) !== -1;
      el.style.display = ok ? '' : 'none';
    });
  }

  // Exposto para páginas que já tenham o objeto /api/me em mãos.
  window.aplicarPermissoesAbas = aplicarPermissoesAbas;
  window.montarMenuNav = montarMenu;
  // A tela de entrada (/inicio) monta os cards a partir DESTA mesma lista e desta
  // mesma regra — para aba nova aparecer nos dois lugares sem duplicar permissão.
  window.NAV_ABAS = ABAS;
  window.NAV_GRUPOS = GRUPOS;
  window.navPodeVer = podeVer;
  window.NAV_DESCRICOES = DESCRICOES;
  window.navBuscar = buscar;
  window.navBotaoTema = botaoTema;       // o /inicio não tem o menu e põe o botão no topo dele

  function iniciar() {
    fetch('/api/me', { credentials: 'same-origin' })
      .then(function (r) { return r.json(); })
      .then(function (j) {
        if (j && j.ok) {
          // O banco vence o localStorage: a escolha foi feita noutra máquina (ou navegador limpo).
          if (window.Tema && (j.tema === 'claro' || j.tema === 'escuro') && j.tema !== Tema.atual()) Tema.aplicar(j.tema);
          montarMenu(j); aplicarPermissoesAbas(j);
        }
      })
      .catch(function () {});
  }

  // Tabela larga (19/11/2026): barra lateral presa no pé da janela + 1ª coluna congelada em toda
  // tabela que rola para o lado. Vem por aqui para valer em todas as telas — inclusive as novas —
  // sem cada uma lembrar do <script>. Ver o cabeçalho do tabela-larga.js.
  if (!window.TabelaLarga && !document.querySelector('script[src="/tabela-larga.js"]')) {
    var tl = document.createElement('script');
    tl.src = '/tabela-larga.js';
    (document.head || document.documentElement).appendChild(tl);
  }

  // Não basta escutar DOMContentLoaded: o PGR injeta este script dinamicamente e
  // script inserido por JS é async — se ele chega depois do evento, o listener
  // nunca dispara e a página fica sem menu. Checar o readyState cobre os dois casos.
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', iniciar);
  } else {
    iniciar();
  }
})();
