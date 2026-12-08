import json
import re
import time
import httpx
from typing import Optional
from datetime import date, datetime
from decimal import Decimal
from models import Empresa, Produto
from app.core.config import settings
from services.nfse_betha import _primeiro_email


API_BASE = settings.NOTAAS_API_URL


def normalizar_datas_nfe(data_emissao, data_saida):
    """Garante que dhSaiEnt nunca seja anterior a dhEmi (Rejeicao 506).

    Aceita os valores como o router envia ("YYYY-MM-DDTHH:MM:SS"). Quando a
    saida vem sem hora, o Postgres antigo (coluna DATE) entregava meia-noite e a
    SEFAZ rejeitava a nota do mesmo dia. Nesse caso a saida assume o horario da
    emissao. Valores que nao parseiam sao devolvidos como vieram.
    """
    if not data_emissao or not data_saida:
        return data_emissao, data_saida

    def _parse(valor):
        if isinstance(valor, datetime):
            return valor
        try:
            return datetime.fromisoformat(str(valor)[:19])
        except (TypeError, ValueError):
            return None

    emissao = _parse(data_emissao)
    saida = _parse(data_saida)
    if emissao is not None and saida is not None and saida < emissao:
        if isinstance(data_emissao, datetime):
            return data_emissao, emissao
        return data_emissao, emissao.strftime("%Y-%m-%dT%H:%M:%S")
    return data_emissao, data_saida



def _http_retry(method: str, url: str, empresa: Empresa, json_body: dict = None, params: dict = None, timeout: int = 30, retries: bool = True):
    headers = _get_headers(empresa)
    for tentativa in (range(3) if retries else range(1)):
        try:
            with httpx.Client(timeout=timeout) as client:
                if method == "GET":
                    resp = client.get(url, headers=headers, params=params)
                elif method == "POST":
                    resp = client.post(url, json=json_body, headers=headers)
                else:
                    resp = client.request(method, url, json=json_body, headers=headers, params=params)
                resp.raise_for_status()
                return resp
        except httpx.HTTPStatusError as e:
            if retries and e.response.status_code in (429, 502, 503, 504) and tentativa < 2:
                time.sleep(2 ** tentativa)
                continue
            raise Exception(f"Erro NotaAs: {e.response.status_code} - {e.response.text}")
        except Exception as e:
            if retries and tentativa < 2:
                time.sleep(2 ** tentativa)
                continue
            raise


def _get_headers(empresa: Empresa) -> dict:
    return {
        "Content-Type": "application/json",
        "x-api-key": empresa.notaas_api_key or "",
    }


def _get_ambiente(empresa: Empresa) -> int:
    return int(empresa.notaas_ambiente or 2)


def emitir_nfe(empresa: Empresa, payload: dict) -> dict:
    url = f"{API_BASE}/nfe/emitir"
    payload["modelo"] = payload.get("modelo", 55)
    # SEM retry: reenviar POST de emissão é não-idempotente e gera DUPLICATA
    # (ex.: 5xx/timeout após a SEFAZ já ter processado).
    resp = _http_retry("POST", url, empresa, json_body=payload, timeout=30, retries=False)
    return resp.json()


def consultar_status(empresa: Empresa, invoice_id: str) -> dict:
    url = f"{API_BASE}/nfe/invoices/{invoice_id}/status"
    resp = _http_retry("GET", url, empresa, timeout=15)
    return resp.json()


def baixar_pdf(empresa: Empresa, invoice_id: str) -> bytes:
    url = f"{API_BASE}/nfe/invoices/{invoice_id}/danfe"
    resp = _http_retry("GET", url, empresa, timeout=30)
    return resp.content


def baixar_xml(empresa: Empresa, invoice_id: str) -> str:
    url = f"{API_BASE}/nfe/invoices/{invoice_id}/xml"
    resp = _http_retry("GET", url, empresa, timeout=30)
    return resp.text


def consultar_municipios(empresa: Empresa, uf: str = None) -> list:
    url = f"{API_BASE}/municipios"
    params = {}
    if uf:
        params["uf"] = uf
    resp = _http_retry("GET", url, empresa, params=params, timeout=15)
    return resp.json()


def cancelar_nfe(empresa: Empresa, invoice_id: str, motivo: str) -> dict:
    url = f"{API_BASE}/nfe/cancelar"
    payload = {"invoiceId": invoice_id, "justificativa": motivo}
    # SEM retry: cancelamento também é não-idempotente.
    resp = _http_retry("POST", url, empresa, json_body=payload, timeout=30, retries=False)
    return resp.json()


def carta_correcao_nfe(empresa: Empresa, invoice_id: str, correcao: str) -> dict:
    """Envia uma Carta de Correção Eletrônica (CC-e) para uma NF-e autorizada.

    Endpoint NotaAs: POST /nfe/invoices/{invoiceId}/correcao
    O envio é síncrono (200 = registrada na SEFAZ). Sem retry: não é
    idempotente e reenvios criariam CC-e duplicadas.
    """
    url = f"{API_BASE}/nfe/invoices/{invoice_id}/correcao"
    payload = {"correcao": correcao}
    resp = _http_retry("POST", url, empresa, json_body=payload, timeout=30, retries=False)
    return resp.json()


def montar_payload_nfe(
    empresa: Empresa,
    cliente,
    itens: list,
    numero_nfe: int = None,
    serie: int = None,
    modelo: int = 55,
    natureza_operacao: str = "Venda de mercadoria",
    cfop: str = None,
    finalidade: str = "normal",
    indicador_presenca: int = 1,
    data_emissao: str = None,
    data_saida: str = None,
    forma_pagamento: str = None,
    duplicatas: list = None,
    observacoes: str = None,
    modalidade_frete: int = 9,
    frete_valor: float = 0,
    transportadora: dict = None,
    crt: int = None,
    suprimir_ibpt: bool = False,
    nfe_referenciada: str = None,
) -> dict:
    cfop = cfop or empresa.cfop_padrao or "5102"
    destino_operacao = 1

    if cliente.estado and empresa.estado and cliente.estado != empresa.estado:
        destino_operacao = 2

    dest_cnpj = _limpar_doc(cliente.cpf_cnpj) if getattr(cliente, 'tipo_pessoa', None) == "juridica" else None
    dest_cpf = _limpar_doc(cliente.cpf_cnpj) if getattr(cliente, 'tipo_pessoa', None) == "fisica" else None
    dest_ie = _limpar_doc(cliente.inscricao_estadual) or None
    indicador_ie_map = {"contribuidor": 1, "isento": 2, "nao_contribuinte": 9}
    indicador_ie = indicador_ie_map.get(getattr(cliente, 'indicador_ie', None), 9)
    if indicador_ie == 9 and dest_ie:
        indicador_ie = 1

    tem_endereco = bool(cliente.endereco and cliente.bairro and cliente.cidade and cliente.estado)
    consumidor_final = 1 if (not dest_cnpj or indicador_ie == 9) else 0

    cod_mun = _to_int(_limpar_doc(cliente.codigo_ibge))
    cep_clean = _limpar_doc(cliente.cep) or ""

    finalidade_map = {"normal": 1, "complementar": 2, "ajuste": 3, "devolucao": 4, "credito": 4, "debito": 1}

    # Mapa forma de pagamento -> tPag da SEFAZ (tabela do grupo <detPag>)
    _TIPO_PAG = {
        "dinheiro": "01", "avista": "01",
        "cheque": "02",
        "cartao_credito": "03",
        "cartao_debito": "04",
        "boleto": "15", "aprazo": "15",
        "transferencia": "18",
        "pix": "17",
        "outro": "99",
        # tPag 90 = Sem Pagamento. E o meio correto para operacoes em que a nota
        # documenta circulacao de bem mas nao ha cobranca (remessa para conserto,
        # bonificacao/amostra, consignacao, remessa para industrializacao).
        # "99 Outros" NAO serve aqui: 99 e lido como pagamento de fato e
        # rejeitado (865 soma dos pagamentos < vNF, 904 valor de pagamento
        # indevido, 871 o meio deveria ser 90).
        "sem_pagamento": "90", "sempagamento": "90", "sem_cobranca": "90",
    }
    tipo_pagamento = _TIPO_PAG.get((forma_pagamento or "").lower(), "01")

    # Pagamentos considerados "a prazo" (admitem grupo de cobrança/duplicatas).
    # Boleto e à prazo mapeiam para "15". Demais tipos (dinheiro, cheque,
    # cartão, pix, transferência, outros) são à vista e NÃO podem levar o
    # grupo <cobr>: a SEFAZ rejeita com cStat 853 ("Dados de cobranca nao
    # devem ser informados para pagamento a vista").
    # O 90 (Sem Pagamento) tambem fica fora: remessa/consignacao nao tem o que
    # faturar, e <cobr> seria duplo erro (853 + pagamento indevido).
    _PAGAMENTOS_PRAZO = {"15"}

    payload = {
        "modelo": modelo,
        # nNF e série devem ser enviados explicitamente: a SEFAZ valida a
        # sequência por série/CNPJ. Se omitidos, a NotaAS usa o próprio
        # contador (dessincronizado da SEFAZ) e a emissão é rejeitada.
        "serie": serie if serie is not None else (empresa.serie_nfe or 1),
        "numero": numero_nfe,
        "finalidade": finalidade_map.get(finalidade, 1),
        "naturezaOperacao": natureza_operacao,
        "destinoOperacao": destino_operacao,
        "presencaComprador": indicador_presenca,
        "consumidorFinal": consumidor_final,
        "dest": {
            "nome": cliente.nome or "Consumidor",
            "cnpj": dest_cnpj,
            "cpf": dest_cpf,
            "ie": dest_ie,
            "indicadorIE": indicador_ie,
            "email": _primeiro_email(cliente.email) or None,
            "endereco": {
                "logradouro": cliente.endereco or "",
                "numero": "SN",
                "bairro": cliente.bairro or "",
                "codigoMunicipio": cod_mun,
                "cidade": cliente.cidade or "",
                "uf": cliente.estado or "",
                "cep": cep_clean,
            } if tem_endereco else None,
        },
        "items": [],
        "pagamentos": [
            {"tipoPagamento": tipo_pagamento, "valor": 0}
        ],
    }

    # Referencia a NF-e de remessa recebida (retorno de conserto, CFOP x.916):
    # o grupo <NFref><refNFe> fica no cabecalho <ide>, que a NotaAS monta a
    # partir de `nfesReferenciadas` (alias `refNFe`). So vale para finalidade
    # normal/complementar/ajuste; em devolucao (4) a NT 2025.002 exige
    # <DFeReferenciado> por item e o campo de cabecalho e ignorado.
    chave_ref = normalizar_chave_nfe(nfe_referenciada)
    if chave_ref and finalidade_map.get(finalidade, 1) != 4:
        payload["nfesReferenciadas"] = [chave_ref]

    for i, item in enumerate(itens):
        descricao = item.get("descricao", "")
        ncm = _obter_ncm(item)
        qtd = float(item.get("quantidade", 1))
        preco = float(item.get("preco_unitario", 0))
        total_item = round(preco * qtd, 2)
        codigo = str(item.get("produto_id", i + 1))

        # Tributação: CST (CRT 2/3) ou CSOSN (CRT 1/4). Enviamos o que o
        # produto traz; a NotaAS valida conforme o CRT da empresa.
        item_payload = {
            "codigo": codigo,
            "descricao": descricao,
            "ncm": ncm,
            "cfop": cfop,
            "unidade": item.get("unidade", "UN"),
            "quantidade": qtd,
            "valorUnitario": preco,
            "valorTotal": total_item,
            "origem": item.get("origem", 0),
        }
        cst = item.get("cst")
        csosn = item.get("csosn")
        # Consistência com o CRT da empresa: SN (1/4) usa CSOSN; Normal (2/3) usa CST.
        # Remove o campo incompatível para evitar rejeição da SEFAZ.
        if crt in (1, 4):
            cst = None
        elif crt in (2, 3):
            csosn = None
        if cst:
            item_payload["cst"] = str(cst)
        if csosn:
            item_payload["csosn"] = str(csosn)
        ali_icms = item.get("aliquota_icms")
        if ali_icms is not None and ali_icms != "":
            item_payload["aliquotaIcms"] = float(ali_icms)
        ali_pis = item.get("aliquota_pis")
        if ali_pis is not None and ali_pis != "":
            item_payload["aliquotaPis"] = float(ali_pis)
        ali_cofins = item.get("aliquota_cofins")
        if ali_cofins is not None and ali_cofins != "":
            item_payload["aliquotaCofins"] = float(ali_cofins)
        if item.get("cest"):
            item_payload["cest"] = str(item.get("cest"))
        if item.get("codigo_beneficio_fiscal"):
            item_payload["codigoBeneficioFiscal"] = str(item.get("codigo_beneficio_fiscal"))
        # Desconto real do item (vDesc) — NÃO enterra no preço unitário
        v_desc = item.get("desconto")
        if v_desc is not None and float(v_desc or 0) > 0:
            item_payload["desconto"] = round(float(v_desc), 2)

        payload["items"].append(item_payload)

    data_emissao, data_saida = normalizar_datas_nfe(data_emissao, data_saida)

    if data_emissao:
        payload["dataEmissao"] = data_emissao
    if data_saida:
        payload["dataSaida"] = data_saida

    # Valor do pagamento = liquido da nota: vProd menos o desconto (vDesc) dos
    # itens, MAIS o frete (que a NotaAS distribui nos itens e soma no vNF).
    # Antes era o bruto, que divergia do vNF quando havia desconto/frete.
    desconto_nota = round(sum(float(i.get("desconto") or 0) for i in payload["items"]), 2)
    total_itens = round(sum(i.get("valorTotal", 0) for i in payload["items"]) - desconto_nota, 2)
    frete_nota = round(float(frete_valor or 0), 2)
    if frete_nota < 0:
        frete_nota = 0.0
    total_nota = round(total_itens + frete_nota, 2)
    # vPag = valor do MEIO DE PAGAMENTO, nao o valor da nota. Em operacao sem
    # cobranca (tPag 90) a SEFAZ exige 0.00 -- mandar o total do bem como
    # pagamento e a rejeicao 904 (e, se mandar 0, a 865).
    if tipo_pagamento == "90":
        payload["pagamentos"][0]["valor"] = 0.0
    else:
        payload["pagamentos"][0]["valor"] = total_nota

    # Cobrança / duplicatas (grupo <cobr>/<dup> — obrigatório em venda a prazo).
    # Cada duplicata = uma parcela do contas a receber gerada no faturamento.
    # Contrato NotaAs: cobranca.fatura{numero,valorOriginal,desconto,valorLiquido}
    # e cobranca.parcelas[]{numero,vencimento,valor}. Nomes divergentes (ex.
    # "duplicatas"/"dataVencimento") são ignorados silenciosamente pela API e o
    # XML sai com <fat> sem nenhum <dup>/<dVenc>.
    if duplicatas and tipo_pagamento in _PAGAMENTOS_PRAZO:
        # Vencimento de fallback: data de emissão (ou hoje) quando a parcela
        # não traz data explícita — evita descartar a duplicata e silenciar o
        # vencimento/parcelas no DANFE.
        # Só monta o grupo de cobrança se a forma de pagamento for a prazo
        # (boleto/à prazo). Para à vista, a SEFAZ proíbe o grupo <cobr> (cStat 853).
        _venc_fallback = ""
        if data_emissao:
            _venc_fallback = str(data_emissao)[:10]
        if not _venc_fallback:
            _venc_fallback = date.today().strftime("%Y-%m-%d")
        parcelas = []
        for idx, d in enumerate(duplicatas):
            valor_parc = round(float(d.get("valor") or 0), 2)
            if valor_parc <= 0:
                continue
            numero_parc = d.get("numero") or (idx + 1)
            parcelas.append({
                "numero": f"{int(numero_parc):03d}" if str(numero_parc).isdigit() else str(numero_parc),
                "vencimento": str(d.get("vencimento") or _venc_fallback)[:10],
                "valor": valor_parc,
            })
        if parcelas:
            total_parcelas = round(sum(p["valor"] for p in parcelas), 2)
            # Fatura: vOrig = bruto, vDesc = desconto dos itens, vLiq = parcelas
            # (que ja sao liquidas). Antes o desconto saia zerado na fatura.
            payload["cobranca"] = {
                "fatura": {
                    "numero": str(numero_nfe or ""),
                    "valorOriginal": round(total_parcelas + (desconto_nota or 0), 2),
                    "desconto": desconto_nota or 0,
                    "valorLiquido": total_parcelas,
                },
                "parcelas": parcelas,
            }

    # Informações complementares (infCpl): observações do usuário + tributos IBPT
    inf_cpl_partes = []
    if observacoes and str(observacoes).strip():
        inf_cpl_partes.append(str(observacoes).strip())

    # Modalidade de frete (grupo transp/modFrete). NotaAs aceita 0..9.
    # 0=CIF(Remetente) 1=FOB(Destinatário) 2=Terceiros 3=Próprio remetente
    # 4=Próprio destinatário 9=Sem ocorrência de transporte (padrão NotaAs).
    try:
        mod_frete = int(modalidade_frete if modalidade_frete is not None else 9)
    except (ValueError, TypeError):
        mod_frete = 9
    if mod_frete not in (0, 1, 2, 3, 4, 9):
        mod_frete = 9
    # Frete informado sem modalidade = CIF (0/Remetente), nunca 9 (sem
    # transporte): a SEFAZ rejeita frete em nota sem ocorrencia de transporte.
    if frete_nota > 0 and mod_frete == 9:
        mod_frete = 0
    transporte = {"modalidadeFrete": mod_frete}
    # Transportadora (grupo transp/transportadora)
    if transportadora:
        t = {
            "nome": transportadora.get("nome"),
            "ie": transportadora.get("inscricao_estadual") or None,
            "endereco": transportadora.get("endereco") or None,
            "cidade": transportadora.get("cidade") or None,
            "uf": transportadora.get("estado") or None,
        }
        doc = _limpar_doc(transportadora.get("cpf_cnpj"))
        if doc and len(doc) == 14:
            t["cnpj"] = doc
        elif doc and len(doc) == 11:
            t["cpf"] = doc
        transporte["transportadora"] = t
    payload["transporte"] = transporte

    # Valor total do frete da nota (distribuído proporcionalmente pela NotaAS)
    if frete_nota > 0:
        payload["valorFrete"] = frete_nota

    # Tributos aproximados IBPT (Lei 12.741/2012)
    # Converte para float: as colunas Numeric vêm como Decimal e 'float * Decimal'
    # (ou 'float + Decimal') quebra em runtime.
    ali_fed = float(empresa.nfe_aliquota_federal or 0.0)
    ali_est = float(empresa.nfe_aliquota_estadual or 0.0)
    # Base do IBPT = mercadorias/servicos (sem frete).
    # `suprimir_ibpt` vem marcado nas operacoes que nao sao venda (remessa para
    # conserto etc.). O texto so e omitido — as observacoes do usuario ficam.
    if not suprimir_ibpt and (ali_fed > 0 or ali_est > 0):
        v_fed = total_itens * ali_fed / 100
        v_est = total_itens * ali_est / 100
        v_tot = v_fed + v_est
        p_tot = ali_fed + ali_est
        inf_cpl_partes.append(
            f"Total aproximado de tributos: R$ {v_tot:.2f} ({p_tot:.2f}%) "
            f"Federais R$ {v_fed:.2f} ({ali_fed:.2f}%) "
            f"Estaduais R$ {v_est:.2f} ({ali_est:.2f}%) . "
            f"Fonte IBPT."
        )
    if inf_cpl_partes:
        payload["infCpl"] = " | ".join(inf_cpl_partes)

    return payload


def normalizar_chave_nfe(valor) -> Optional[str]:
    """Normaliza e valida a chave da NF-e referenciada (44 posicoes).

    Aceita letras e numeros porque a NT Conjunta 2025.001 admite CNPJ
    alfanumerico nas posicoes 7 a 20; chaves antigas continuam so com digitos.
    Espacos e separadores usuais (ponto, barra, hifen) sao removidos.
    Vazio/None devolve None; formato invalido levanta ValueError, pois a SEFAZ
    rejeitaria a nota (e o numero seria consumido sem necessidade).
    """
    if valor is None:
        return None
    chave = re.sub(r"[\s.\-/]", "", str(valor)).upper()
    if not chave:
        return None
    if len(chave) != 44 or re.fullmatch(r"[A-Z0-9]{44}", chave) is None:
        raise ValueError(
            "A chave da NF-e referenciada deve ter 44 caracteres alfanumericos."
        )
    return chave


def _to_int(val):
    if val is None:
        return None
    try:
        return int(val)
    except (ValueError, TypeError):
        return None


def cfop_nao_venda(cfop) -> bool:
    """True quando o CFOP de saida NAO representa uma venda.

    A Lei 12.741/2012 (total aproximado de tributos) incide na venda. Remessa
    para conserto, retorno, consignacao, bonificacao/amostra, demonstracao,
    industrializacao por encomenda e transferencia apenas movimentam o bem, sem
    receita — nesses casos o texto IBPT e suprimido por padrao.

    Regra por grupo do CFOP (Anexo II do Convenio SINIEF):
      x.2xx  devolucoes de compra (saida sem receita)
      x.9xx  remessas, retornos e outras saidas nao especificadas
      x.5xx  ativo imobilizado/uso e consumo — exceto x.551 (venda de bem)
      x.15x  transferencias de producao/mercadoria entre estabelecimentos

    Qualquer outro codigo (vendas x.1xx/x.4xx, servicos x.3xx) e tratado como
    venda: o padrao seguro e MANTER o texto, ja que a obrigacao e legal. O
    usuario pode reverter nota a nota pelo campo `suprimir_ibpt`.
    """
    c = "".join(ch for ch in str(cfop or "") if ch.isdigit())
    if len(c) != 4 or c[0] not in "567":
        return False
    grupo, final = c[1], c[2:]
    if grupo in ("2", "9"):
        return True
    if grupo == "5":
        return final != "51"          # 5.551/6.551/7.551 = venda de ativo
    if grupo == "1" and final in ("51", "52"):
        return True                   # transferencia entre estabelecimentos
    return False


def _limpar_doc(valor) -> Optional[str]:
    if not valor:
        return None
    return "".join(c for c in str(valor) if c.isdigit())


def _obter_ncm(item: dict) -> str:
    return item.get("ncm") or "99999999"


def _tributos_do_produto(produto) -> dict:
    """Extrai os campos de tributação do produto para o payload do item."""
    if not produto:
        return {}
    return {
        "cst": getattr(produto, "cst", None),
        "csosn": getattr(produto, "csosn", None),
        "aliquota_icms": getattr(produto, "aliquota_icms", None),
        "aliquota_pis": getattr(produto, "aliquota_pis", None),
        "aliquota_cofins": getattr(produto, "aliquota_cofins", None),
        "cest": getattr(produto, "cest", None),
        "codigo_beneficio_fiscal": getattr(produto, "codigo_beneficio_fiscal", None),
    }


def _mesclar_tributos(item: dict, tributos: dict) -> dict:
    for k, v in tributos.items():
        if v is not None and item.get(k) is None:
            item[k] = v
    return item


def explodir_itens(pedido=None, os=None, db=None) -> tuple:
    itens_nfe = []
    itens_nfse = []

    if pedido:
        for item in pedido.itens:
            # Itens-filho de kit (item_pai_id) sao representados pela explosao
            # do kit-pai; pular aqui para nao duplicar na NFe.
            if item.item_pai_id is not None:
                continue
            produto = item.produto
            if not produto:
                continue
            if produto.tipo == "produto":
                item_nfe = {
                    "produto_id": produto.id,
                    "descricao": item.descricao or produto.nome,
                    "ncm": produto.ncm,
                    "unidade": produto.unidade or "UN",
                    "quantidade": item.quantidade or 1,
                    "preco_unitario": item.preco_unitario or 0,
                    "origem": produto.origem or 0,
                    "variacao_id": item.variacao_id,
                }
                _mesclar_tributos(item_nfe, _tributos_do_produto(produto))
                itens_nfe.append(item_nfe)
            elif produto.tipo == "servico":
                itens_nfse.append(item)
            elif produto.tipo == "kit" and db:
                _explodir_kit(db, produto, item.quantidade or 1, itens_nfe, itens_nfse,
                              valor_kit=item.total)

    if os:
        if os.valor_pecas and os.valor_pecas > 0:
            pecas = []
            if os.pecas_utilizadas:
                try:
                    data = json.loads(os.pecas_utilizadas)
                    if isinstance(data, list):
                        pecas = data
                except (json.JSONDecodeError, TypeError):
                    pecas = []
            if pecas:
                for p in pecas:
                    pid = p.get("id")
                    prod = db.query(Produto).filter(Produto.id == pid).first() if pid else None
                    qtd = float(p.get("qtd", 1) or 1)
                    preco = float(p.get("preco", 0) or 0)
                    itens_nfe.append({
                        "produto_id": pid,
                        "descricao": p.get("nome") or (prod.nome if prod else "Peça"),
                        "ncm": (prod.ncm if (prod and prod.ncm) else "99999999"),
                        "unidade": (prod.unidade or "UN") if prod else "UN",
                        "quantidade": qtd,
                        "preco_unitario": preco,
                        "origem": (prod.origem if (prod and prod.origem is not None) else 0),
                    })
                    _mesclar_tributos(itens_nfe[-1], _tributos_do_produto(prod))
            else:
                itens_nfe.append({
                    "produto_id": None,
                    "descricao": "Peças diversas",
                    "ncm": "99999999",
                    "unidade": "UN",
                    "quantidade": 1,
                    "preco_unitario": os.valor_pecas,
                    "origem": 0,
                })

    return itens_nfe, itens_nfse


def _explodir_kit(db, produto, quantidade, itens_nfe, itens_nfse, valor_kit=None):
    from models import ProdutoComposicao
    composicoes = db.query(ProdutoComposicao).filter(
        ProdutoComposicao.produto_pai_id == produto.id
    ).all()
    # Coleta as folhas (produtos) com o preco ATUAL do insumo; serviços continuam
    # sendo anexados como objeto (comportamento original). Depois, se o valor
    # negociado do kit (valor_kit) foi informado, escala os precos unitarios das
    # folhas para que o total da NF bata com o total negociado do pedido/consolidação
    # (evita divergência NF x pedido quando o preco do insumo mudou ou houve desconto).
    folhas_nfe = []
    for comp in composicoes:
        insumo = comp.insumo
        if not insumo:
            continue
        qtd = float(comp.quantidade_padrao or 1) * float(quantidade)
        if insumo.tipo == "produto":
            folha = {
                "produto_id": insumo.id,
                "descricao": insumo.nome,
                "ncm": insumo.ncm,
                "unidade": insumo.unidade or "UN",
                "quantidade": qtd,
                "preco_unitario": insumo.preco,
                "origem": insumo.origem or 0,
            }
            _mesclar_tributos(folha, _tributos_do_produto(insumo))
            folhas_nfe.append(folha)
        elif insumo.tipo == "servico":
            # Servico insumo do kit: anexa como item normalizado (Igual as
            # folhas de produto), para que a geracao da NFSe trate统一mente
            # objetos PedidoConsolidadoItem e dicionarios do kit.
            itens_nfse.append({
                "produto_id": insumo.id,
                "descricao": insumo.nome,
                "quantidade": qtd,
                "preco_unitario": insumo.preco or 0,
                "total": Decimal(str(insumo.preco or 0)) * Decimal(str(qtd)),
                "produto": insumo,
            })
        elif insumo.tipo == "kit":
            _explodir_kit(db, insumo, qtd, folhas_nfe, itens_nfse, valor_kit=None)
    if valor_kit:
        soma = sum(Decimal(str(f.get("preco_unitario") or 0)) * Decimal(str(f.get("quantidade") or 0)) for f in folhas_nfe)
        if soma > 0:
            fator = float(valor_kit) / float(soma)
            for f in folhas_nfe:
                f["preco_unitario"] = Decimal(str(f.get("preco_unitario") or 0)) * Decimal(str(fator))
    itens_nfe.extend(folhas_nfe)


def explodir_itens_consolidacao(consolidacao=None, db=None) -> tuple:
    """Explode itens de uma consolidação separando produtos (NFe) e serviços (NFSe)"""
    itens_nfe = []
    itens_nfse = []

    if consolidacao:
        for item in consolidacao.itens:
            produto = item.produto
            if not produto:
                continue
            if produto.tipo == "produto":
                item_nfe = {
                    "produto_id": produto.id,
                    "descricao": item.descricao or produto.nome,
                    "ncm": produto.ncm,
                    "unidade": produto.unidade or "UN",
                    "quantidade": item.quantidade or 1,
                    "preco_unitario": item.preco_unitario or 0,
                    "origem": produto.origem or 0,
                    "variacao_id": item.variacao_id,
                }
                _mesclar_tributos(item_nfe, _tributos_do_produto(produto))
                itens_nfe.append(item_nfe)
            elif produto.tipo == "servico":
                itens_nfse.append(item)
            elif produto.tipo == "kit" and db:
                _explodir_kit(db, produto, item.quantidade or 1, itens_nfe, itens_nfse,
                              valor_kit=item.total)

    return itens_nfe, itens_nfse
