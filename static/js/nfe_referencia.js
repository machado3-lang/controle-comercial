/* Referência à NF-e de remessa recebida (retorno de conserto).
 *
 * Preenche a chave de 44 posições no cabeçalho da nota (<NFref><refNFe>).
 * O campo é sempre opcional: vazio mantém o payload exatamente como era.
 * O seletor lista as NF-e recebidas (NFeDistribuida) com filtros por número,
 * fornecedor/emitente, chave e período; a digitação manual continua
 * funcionando quando a nota não está na distribuição DF-e.
 */
(function () {
  'use strict';

  var CHAVE_TAMANHO = 44;
  var LIMITE_OPCOES = 100;
  var seqBusca = 0;
  var timerBusca = null;

  function normalizar(valor) {
    return String(valor || '')
      .toUpperCase()
      .replace(/[^A-Z0-9]/g, '')
      .slice(0, CHAVE_TAMANHO);
  }

  function byId(id) {
    return document.getElementById(id);
  }

  function getBox() {
    return byId('nfeReferenciaBox');
  }

  function getInput() {
    return byId('nfeRefInput');
  }

  function getStatus() {
    return byId('nfeRefStatus');
  }

  function getResultado() {
    return byId('nfeRefResultado');
  }

  function getAviso() {
    return byId('nfeRefAviso');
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
    var inputCfop = byId('inputCfop');
    return inputCfop ? inputCfop.value : '';
  }

  function finalidadeAtual() {
    var box = getBox();
    if (box && box.dataset.finalidade) return String(box.dataset.finalidade);
    var sel = byId('inputFinalidade');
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

  function preencherResultado(quantidade) {
    var resultado = getResultado();
    if (!resultado) return;
    if (!quantidade) {
      resultado.textContent = 'Nenhuma nota encontrada com esses filtros.';
      resultado.className = 'text-xs text-amber-300';
      return;
    }
    var texto = quantidade + (quantidade === 1 ? ' nota encontrada' : ' notas encontradas');
    if (quantidade >= LIMITE_OPCOES) {
      texto += ' — refine a busca para ver as demais';
    }
    resultado.textContent = texto;
    resultado.className = 'text-xs text-slate-500';
  }

  async function carregarOpcoes() {
    var select = byId('nfeRefSelect');
    if (!select) return;

    var busca = byId('nfeRefBusca');
    var inicio = byId('nfeRefDataInicio');
    var fim = byId('nfeRefDataFim');

    var params = new URLSearchParams();
    if (busca && busca.value.trim()) params.set('q', busca.value.trim());
    if (inicio && inicio.value) params.set('data_inicio', inicio.value);
    if (fim && fim.value) params.set('data_fim', fim.value);
    params.set('limite', String(LIMITE_OPCOES));

    var atual = ++seqBusca;
    var resultado = getResultado();
    if (resultado) {
      resultado.textContent = 'Buscando NF-e recebidas...';
      resultado.className = 'text-xs text-slate-500';
    }

    try {
      var resp = await fetch('/nfe/recebidas/opcoes?' + params.toString(), {
        credentials: 'same-origin'
      });
      if (!resp.ok) throw new Error('HTTP ' + resp.status);
      var dados = await resp.json();
      if (atual !== seqBusca) return; // chegou resposta antiga: ignora

      var opcoes = dados.opcoes || [];
      var chaveAtual = normalizar(getInput() ? getInput().value : '');

      select.innerHTML = '';
      var vazia = document.createElement('option');
      vazia.value = '';
      vazia.textContent = opcoes.length
        ? 'Selecionar NF-e recebida...'
        : 'Nenhuma NF-e encontrada — digite a chave';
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

      if (chaveAtual) select.value = chaveAtual;
      preencherResultado(opcoes.length);
    } catch (e) {
      if (atual !== seqBusca) return;
      select.innerHTML = '';
      var falha = document.createElement('option');
      falha.value = '';
      falha.textContent = 'Não foi possível carregar as NF-e recebidas';
      select.appendChild(falha);
      select.title = 'Falha ao buscar NF-e recebidas: ' + (e && e.message ? e.message : e);
      if (resultado) {
        resultado.textContent = 'Erro ao buscar NF-e recebidas.';
        resultado.className = 'text-xs text-rose-300';
      }
    }
  }

  function agendarBusca() {
    if (timerBusca) clearTimeout(timerBusca);
    timerBusca = setTimeout(carregarOpcoes, 350);
  }

  function iniciar() {
    var box = getBox();
    var input = getInput();
    if (!box || !input) return;

    input.addEventListener('input', atualizarEstado);
    input.addEventListener('blur', atualizarEstado);

    var select = byId('nfeRefSelect');
    if (select) {
      select.addEventListener('change', function () {
        if (!select.value) return;
        input.value = normalizar(select.value);
        atualizarEstado();
      });
    }

    var busca = byId('nfeRefBusca');
    if (busca) busca.addEventListener('input', agendarBusca);

    var inicio = byId('nfeRefDataInicio');
    if (inicio) inicio.addEventListener('change', carregarOpcoes);

    var fim = byId('nfeRefDataFim');
    if (fim) fim.addEventListener('change', carregarOpcoes);

    var limpar = byId('nfeRefLimparFiltros');
    if (limpar) {
      limpar.addEventListener('click', function () {
        if (busca) busca.value = '';
        if (inicio) inicio.value = '';
        if (fim) fim.value = '';
        carregarOpcoes();
      });
    }

    var cfopInput = byId('inputCfop');
    if (cfopInput) cfopInput.addEventListener('input', atualizarEstado);
    var finalidadeSelect = byId('inputFinalidade');
    if (finalidadeSelect) finalidadeSelect.addEventListener('change', atualizarEstado);

    atualizarEstado();
    carregarOpcoes();
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', iniciar);
  } else {
    iniciar();
  }
})();
