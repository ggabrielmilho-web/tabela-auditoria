'use strict';
/* Tema claro/escuro — o lado JS do tema.css.
 *
 * Carregado no <head> de toda tela, DEPOIS do tema.css e do anti-piscada (a linha inline que
 * aplica data-tema="claro" antes da 1ª pintura). A ordem importa: corTema() lê a variável
 * computada; se rodasse antes do tema.css, voltaria vazio (no JOGA/Multpel foi assim que a
 * grade dos gráficos saiu escura no tema claro).
 *
 * Canvas (Chart.js, desenho próprio) e Leaflet não leem CSS: quem pinta neles pede a cor com
 * corTema('--text-dim') no momento de desenhar e redesenha quando o tema troca — ouvindo o
 * evento 'tema' na window (Tema.aoTrocar(fn)).
 *
 * De propósito NÃO mexe em Chart.defaults: cada gráfico das telas traz a própria cor, e mudar o
 * default mudaria o escuro de quem dependia dele.
 */
(function () {
  var CHAVE = 'rizza:tema';
  var raiz = document.documentElement;

  // corTema('--text-dim') -> '#94a3b8' (o valor como está no tema.css, no tema atual)
  function corTema(nome, fallback) {
    var v = getComputedStyle(raiz).getPropertyValue(nome).trim();
    return v || fallback || '';
  }

  // 'var(--x)' -> a cor; qualquer outra coisa volta igual. Para mapas de cor que servem ao
  // HTML (var funciona) e também ao Leaflet/canvas (precisa do valor).
  corTema.resolver = function (v) {
    var m = /^var\(\s*(--[\w-]+)\s*\)$/.exec(v || '');
    return m ? corTema(m[1]) : v;
  };

  // rgba a partir da tripla do tema: corTemaA('--text-dim-rgb', .08) -> 'rgba(148,163,184,0.08)'
  function corTemaA(nomeRgb, alfa) {
    var t = corTema(nomeRgb).replace(/\s+/g, '');
    return t ? 'rgba(' + t + ',' + alfa + ')' : '';
  }

  function atual() {
    return raiz.dataset.tema === 'claro' ? 'claro' : 'escuro';
  }

  // ── Mapas (Leaflet + basemaps CARTO) ──
  // As telas pedem 'dark_nolabels' / 'dark_only_labels'. Em vez de cada tela saber do tema, o
  // /mapa-config.js (que toda tela de mapa carrega logo depois do leaflet.js) chama
  // Tema.ligarLeaflet(): toda camada CARTO criada dali em diante nasce no tom do tema e é
  // lembrada, para a troca ao vivo só trocar a URL (setUrl), sem refazer o mapa.
  var camadasCarto = [];
  function urlCarto(url) {
    var tom = atual() === 'claro' ? 'light_' : 'dark_';
    return typeof url === 'string' ? url.replace(/(basemaps\.cartocdn\.com\/)(dark_|light_)/, '$1' + tom) : url;
  }
  function ligarLeaflet() {
    if (!window.L || !L.TileLayer || L.TileLayer.__tema) return;
    L.TileLayer.__tema = true;
    var orig = L.TileLayer.prototype.initialize;
    L.TileLayer.prototype.initialize = function (url, opcoes) {
      var carto = typeof url === 'string' && /basemaps\.cartocdn\.com\//.test(url);
      orig.call(this, carto ? urlCarto(url) : url, opcoes);
      if (carto) camadasCarto.push(this);
    };
  }

  function aplicar(t, gravar) {
    if (t === 'claro') raiz.dataset.tema = 'claro';
    else raiz.removeAttribute('data-tema');            // ausência = escuro (o padrão)
    if (gravar !== false) {
      try { localStorage.setItem(CHAVE, atual()); } catch (e) { /* modo privado: sem persistência local */ }
    }
    camadasCarto.forEach(function (c) { try { c.setUrl(urlCarto(c._url)); } catch (e) { /* camada removida */ } });
    try { window.dispatchEvent(new Event('tema')); } catch (e) { /* navegador muito antigo */ }
  }

  // ── Carregando (o desenho está no tema.css: .spinner, .rz-veu, .rz-bloco) ──
  // Carregando.sobre(alvo, texto): na troca de mês/período, o conteúdo antigo fica apagado e o
  // mapa da Rizza gira por cima com o período escrito — sem isso o seletor já mostra o mês novo
  // e a tela segue com o antigo. Devolve fim(); fim.texto('...') troca o texto no meio.
  //  - só aparece depois de 300 ms: resposta rápida não pisca;
  //  - um véu por alvo: chamar de novo (trocou o mês no meio) substitui o anterior, e o fim()
  //    do pedido velho não tira o véu do novo;
  //  - chamar fim() ANTES de redesenhar o alvo (o véu fica dentro dele).
  function sobre(alvo, texto) {
    if (typeof alvo === 'string') alvo = document.getElementById(alvo) || document.querySelector(alvo);
    var nada = function () {}; nada.texto = nada;
    if (!alvo) return nada;
    if (alvo._rzFim) alvo._rzFim();
    var veu = null, txt = texto || '', pos = false;
    var t = setTimeout(function () {
      if (getComputedStyle(alvo).position === 'static') { alvo.classList.add('rz-alvo'); pos = true; }
      alvo.classList.add('rz-ocupado');
      veu = document.createElement('div');
      veu.className = 'rz-veu';
      veu.setAttribute('role', 'status');
      veu.innerHTML = '<div class="rz-veu-in"><div class="spinner"></div><div class="rz-texto"></div></div>';
      veu.querySelector('.rz-texto').textContent = txt;
      alvo.appendChild(veu);
    }, 300);
    function fim() {
      clearTimeout(t);
      if (alvo._rzFim !== fim) return;
      alvo._rzFim = null;
      alvo.classList.remove('rz-ocupado');
      if (pos) alvo.classList.remove('rz-alvo');
      if (veu && veu.parentNode) veu.parentNode.removeChild(veu);
    }
    fim.texto = function (s) { txt = s || ''; if (veu) veu.querySelector('.rz-texto').textContent = txt; };
    alvo._rzFim = fim;
    return fim;
  }
  // Carregando.html(texto): o bloco para pôr NO LUGAR do conteúdo (primeira abertura, tabela vazia)
  function html(texto) {
    var e = String(texto == null ? '' : texto).replace(/[&<>"]/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c];
    });
    return '<div class="rz-bloco"><div class="spinner"></div>' + (e ? '<div>' + e + '</div>' : '') + '</div>';
  }
  window.Carregando = { sobre: sobre, html: html };

  window.corTema = corTema;
  window.corTemaA = corTemaA;
  window.Tema = {
    atual: atual,
    aplicar: aplicar,
    ligarLeaflet: ligarLeaflet,
    aoTrocar: function (fn) { window.addEventListener('tema', fn); },
  };
})();
