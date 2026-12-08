/* Referência à NF-e de remessa recebida (retorno de conserto).
 *
 * Preenche a chave de 44 posições no cabeçalho da nota (<NFref><refNFe>).
 * O campo é sempre opcional: vazio mantém o payload exatamente como era.
 * O seletor lista as NF-e recebidas (NFeDistribuida) e apenas copia a chave
 * para o campo — a digitação manual continua funcionando quando a nota não
 * está na distribuição DF-e.
 */
(function () {
  'use strict';

  var CHAVE_TAMANHO = 44;

  function normalizar(valor) {
    return String(valor || '')
      .toUpperCase()
      .replace(/[^A-Z0-9]/g, '')
      .slice(0, CHAVE_TAMANHO);
  }

  function getBox() {
    return document.getElementById('nfeReferenciaBox');
  }

  function getInput() {
    return document.getElementById('nfeRefInput');
  }

  function getAviso() {
    return document.getElementById('nfeRefAviso');
  }

  function getStatus() {
    return document.getElementById('nfeRefStatus');
  }

  function mostrarAviso(texto, cor) {
    var aviso = getAviso();
    if (!aviso) return;
    if (!texto) {
      aviso.classList.add('hidden');
      aviso.textContent = '';
      return;
    }
    aviso.textContent = texto;
    aviso.classList.remove('hidden');
    aviso.classList.toggle('text-amber-300', cor === 'amber');
    aviso.classList.toggle('text-rose-300', cor === 'rose');
  }

  function cfopAtual() {
    var box = getBox();
    if (box && box.dataset.cfop) return String(box.dataset.cfop);
    var inputCfop = document.getElementById('inputCfop');
    return inputCfop ? inputCfop.value : '';
  }

  function finalidadeAtual() {
    var box = getBox();
    if (box && box.dataset.finalidade) return String(box.dataset.finalidade);
    var sel = document.getElementById('inputFinalidade');
    return sel ? sel.value : 'normal';
  }

  function atualizarEstado() {
    var input = getInput();
    if (!input) return;

    var chave = normalizar(input.value);
    if (input.value !== chave) input.value = chave;

    var status = getStatus();
    if (status) {
      if (!chave) {
        status.textContent = 'Nenhuma NF-e referenciada.';
        status.className = 'text-xs text-slate-500 mt-1';
      } else if (chave.length < CHAVE_TAMANHO) {
        status.textContent = 'Faltam ' + (CHAVE_TAMANHO - chave.length) + ' caracteres.';
        status.className = 'text-xs text-amber-300 mt-1';
      } else {
        status.textContent = 'Chave completa (44 caracteres).';
        status.className = 'text-xs text-emerald-300 mt-1';
      }
    }

    var finalidade = finalidadeAtual();
    if (chave && (finalidade === 'devolucao' || finalidade === 'credito')) {
      mostrarAviso(
        'Em devolução/crédito a NF-e original deve ser referenciada por item ' +
        '(<DFeReferenciado>). Esta chave de cabeçalho não será enviada.',
        'rose'
      );
      return;
    }

    var cfop = String(cfopAtual() || '').replace(/\D/g, '');
    var cfopRetorno = cfop.length === 4 && cfop.slice(1) === '916';
    if (!chave && cfopRetorno) {
      mostrarAviso(
        'CFOP ' + cfop + ' é retorno de mercadoria recebida para conserto. ' +
        'Informe a chave da NF-e de remessa para vincular a nota.',
        'amber'
      );
      return;
    }

    mostrarAviso('', '');
  }

  async function carregarOpcoes() {
    var select = document.getElementById('nfeRefSelect');
    if (!select || select.dataset.carregado === '1') return;
    select.dataset.carregado = '1';
    var textoOriginal = select.options.length ? select.options[0].textContent : 'Carregando NF-e recebidas...';

    try {
      var resp = await fetch('/nfe/recebidas/opcoes', { credentials: 'same-origin' });
      if (!resp.ok) throw new Error('HTTP ' + resp.status);
      var dados = await resp.json();
      var opcoes = dados.opcoes || [];

      select.innerHTML = '';
      var vazia = document.createElement('option');
      vazia.value = '';
      vazia.textContent = opcoes.length
        ? 'Selecionar NF-e recebida (opcional)...'
        : 'Nenhuma NF-e recebida encontrada — digite a chave';
      select.appendChild(vazia);

      opcoes.forEach(function (o) {
        var opt = document.createElement('option');
        opt.value = o.chave;
        var partes = [];
        if (o.numero) partes.push('#' + o.numero);
        if (o.emitente) partes.push(o.emitente);
        if (o.data) partes.push(o.data);
        opt.textContent = partes.join(' - ') || o.chave;
        select.appendChild(opt);
      });
    } catch (e) {
      select.innerHTML = '';
      var falha = document.createElement('option');
      falha.value = '';
      falha.textContent = 'Não foi possível carregar as NF-e recebidas';
      select.appendChild(falha);
      select.title = 'Falha ao buscar NF-e recebidas: ' + (e && e.message ? e.message : e);
    }
    select.dataset.carregado = '1';
    select.title = textoOriginal;
  }

  function iniciar() {
    var box = getBox();
    var input = getInput();
    if (!box || !input) return;

    input.addEventListener('input', atualizarEstado);
    input.addEventListener('blur', atualizarEstado);

    var select = document.getElementById('nfeRefSelect');
    if (select) {
      select.addEventListener('change', function () {
        if (!select.value) return;
        input.value = normalizar(select.value);
        atualizarEstado();
      });
      carregarOpcoes();
    }

    var cfopInput = document.getElementById('inputCfop');
    if (cfopInput) cfopInput.addEventListener('input', atualizarEstado);
    var finalidadeSelect = document.getElementById('inputFinalidade');
    if (finalidadeSelect) finalidadeSelect.addEventListener('change', atualizarEstado);

    atualizarEstado();
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', iniciar);
  } else {
    iniciar();
  }
})();
