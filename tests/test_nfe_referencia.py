"""Referência à NF-e de remessa recebida (retorno de conserto).

O retorno de mercadoria recebida para conserto (CFOP 5916/6916, finalidade
normal) referencia a NF-e de remessa no cabeçalho: a NotaAS serializa
`nfesReferenciadas` como <NFref><refNFe> dentro de <ide>.

Regras cobertas:
- campo vazio mantém o payload exatamente como era (nenhuma quebra nas notas
  de venda/OS existentes);
- chave válida entra como lista de uma posição;
- em devolução/crédito (finalidade 4) a referência NÃO vai no cabeçalho,
  porque a NT 2025.002 exige <DFeReferenciado> por item;
- a chave é persistida nos fluxos de OS e avulsa e editável na prévia.
"""
import json
import re
from decimal import Decimal

import pytest
from httpx import AsyncClient
from sqlalchemy.orm import Session

from models import NFeDistribuida, OrdemServico
from models_nfe import NFe
from services.nfe_notaas import montar_payload_nfe, normalizar_chave_nfe
from routers.nfe import emitir_os_submit
from tests.conftest import criar_cliente_teste


# Chave sintética de 44 posições (o formato é validado; o DV é da SEFAZ).
CHAVE = "35240112345678000195550010000044751000044751"
assert len(CHAVE) == 44


class _EmpresaFake:
    cfop_padrao = "5102"
    estado = "MS"
    serie_nfe = 1
    nfe_aliquota_federal = 15.67
    nfe_aliquota_estadual = 17.00


class _ClienteFake:
    nome = "OLIMAC PONTO E ACESSO LTDA"
    cpf_cnpj = "01961119000193"
    tipo_pessoa = "juridica"
    inscricao_estadual = "282377476"
    indicador_ie = "contribuidor"
    endereco = "Avenida Joaquim Dornelas"
    bairro = "Amamba"
    cidade = "Campo Grande"
    estado = "MS"
    codigo_ibge = "5002704"
    cep = "79005320"
    email = "adm@olimacms.com.br"


_ITENS = [{
    "produto_id": 1,
    "descricao": "Controlador de Acesso",
    "ncm": "85437099",
    "unidade": "UN",
    "quantidade": 1,
    "preco_unitario": 1790.0,
    "origem": 0,
}]


# ------------------------------------------------------------------ unitario

def test_chave_vazia_nao_referencia():
    assert normalizar_chave_nfe(None) is None
    assert normalizar_chave_nfe("") is None
    assert normalizar_chave_nfe("   ") is None


def test_chave_remove_separadores_e_normaliza_caixa():
    formatada = "3524 0112.3456/7800-0195 5500 1000 0044 7510 0004 4751"
    assert normalizar_chave_nfe(formatada) == CHAVE
    assert normalizar_chave_nfe(CHAVE.lower()) == CHAVE


def test_chave_com_tamanho_ou_caractere_invalido_falha():
    with pytest.raises(ValueError):
        normalizar_chave_nfe("123")
    with pytest.raises(ValueError):
        normalizar_chave_nfe("1" * 45)
    with pytest.raises(ValueError):
        normalizar_chave_nfe("1" * 43 + "@")


def test_payload_sem_chave_nao_muda_nada():
    payload = montar_payload_nfe(
        _EmpresaFake(), _ClienteFake(), _ITENS,
        numero_nfe=5000, cfop="5916",
        nfe_referenciada="",
    )
    assert "nfesReferenciadas" not in payload


def test_payload_retorno_referencia_no_cabecalho():
    payload = montar_payload_nfe(
        _EmpresaFake(), _ClienteFake(), _ITENS,
        numero_nfe=5001, cfop="5916",
        nfe_referenciada=CHAVE,
    )
    assert payload["nfesReferenciadas"] == [CHAVE]


def test_payload_devolucao_nao_envia_referencia_de_cabecalho():
    payload = montar_payload_nfe(
        _EmpresaFake(), _ClienteFake(), _ITENS,
        numero_nfe=5002, cfop="5202", finalidade="devolucao",
        nfe_referenciada=CHAVE,
    )
    assert "nfesReferenciadas" not in payload


def test_payload_credito_nao_envia_referencia_de_cabecalho():
    payload = montar_payload_nfe(
        _EmpresaFake(), _ClienteFake(), _ITENS,
        numero_nfe=5003, cfop="5202", finalidade="credito",
        nfe_referenciada=CHAVE,
    )
    assert "nfesReferenciadas" not in payload


# ---------------------------------------------------------------- integracao

async def _csrf(client: AsyncClient, url: str) -> str:
    resp = await client.get(url)
    assert resp.status_code == 200
    m = re.search(r'name="csrf_token"\s+value="([^"]+)"', resp.text)
    return m.group(1) if m else "dummy"


class FakeRequest:
    def __init__(self):
        self.session = {}
        self.headers = {}


def _criar_os(db_session, pecas=270):
    cliente = criar_cliente_teste(db_session)
    cliente.isento_ie = True
    db_session.commit()
    os_ = OrdemServico(
        cliente_id=cliente.id, equipamento="Notebook Dell",
        valor_servico=220, valor_pecas=pecas,
        valor_total=Decimal(str(pecas + 220)),
        pecas_utilizadas=json.dumps(
            [{"nome": "Teclado", "qtd": 1.0, "preco": float(pecas)}]
        ),
        servicos_executados=json.dumps(
            [{"nome": "Assistência técnica", "qtd": 1.0, "preco": 220.0}]
        ),
    )
    db_session.add(os_)
    db_session.commit()
    db_session.refresh(os_)
    return os_


def test_os_persiste_nfe_referenciada(db_session: Session, test_empresa):
    test_empresa.notaas_api_key = "test-key"
    db_session.commit()
    os_ = _criar_os(db_session)

    emitir_os_submit(
        FakeRequest(), os_.id, db_session, natureza_operacao="Retorno de conserto",
        cfop="5916", nfe_referenciada=CHAVE,
    )

    db_session.expire_all()
    nfe = db_session.query(NFe).filter(NFe.os_id == os_.id).first()
    assert nfe is not None
    assert nfe.nfe_referenciada == CHAVE


def test_os_chave_invalida_nao_cria_rascunho(db_session: Session, test_empresa):
    test_empresa.notaas_api_key = "test-key"
    db_session.commit()
    os_ = _criar_os(db_session)

    req = FakeRequest()
    emitir_os_submit(
        req, os_.id, db_session, natureza_operacao="Retorno de conserto",
        cfop="5916", nfe_referenciada="123",
    )

    assert "44 caracteres" in req.session.get("error", "")
    assert db_session.query(NFe).filter(NFe.os_id == os_.id).first() is None


@pytest.mark.asyncio
async def test_avulsa_persiste_nfe_referenciada(
    authenticated_client: AsyncClient, db_session: Session, test_empresa
):
    test_empresa.notaas_api_key = "test-key"
    db_session.commit()

    cliente = criar_cliente_teste(db_session, inscricao_estadual="123456")
    cliente.tipo_pessoa = "juridica"
    db_session.commit()

    itens = [{
        "produto_id": None, "descricao": "Controlador", "ncm": "85437099",
        "unidade": "UN", "quantidade": 1, "preco_unitario": 1790.0,
    }]
    csrf = await _csrf(authenticated_client, "/nfe/emitir/avulsa")
    resp = await authenticated_client.post("/nfe/emitir/avulsa", data={
        "csrf_token": csrf,
        "cliente_id": str(cliente.id),
        "natureza_operacao": "Retorno de mercadoria recebida para conserto",
        "cfop": "5916",
        "itens_json": json.dumps(itens),
        "forma_pagamento": "sem_pagamento",
        "nfe_referenciada": CHAVE.lower(),
    })
    assert resp.status_code == 303

    db_session.expire_all()
    nfe = db_session.query(NFe).filter(NFe.cliente_id == cliente.id).first()
    assert nfe is not None
    assert nfe.nfe_referenciada == CHAVE


@pytest.mark.asyncio
async def test_previa_edita_e_limpa_referencia(
    authenticated_client: AsyncClient, db_session: Session, test_empresa
):
    cliente = criar_cliente_teste(db_session)
    nfe = NFe(
        cliente_id=cliente.id, numero=9101, serie=1, status="rascunho",
        cfop="5916", natureza_operacao="Retorno de conserto",
        valor_total=Decimal("1790.00"),
    )
    db_session.add(nfe)
    db_session.commit()
    db_session.refresh(nfe)

    csrf = await _csrf(authenticated_client, f"/nfe/{nfe.id}/previa")
    resp = await authenticated_client.post(f"/nfe/{nfe.id}/referencia", data={
        "csrf_token": csrf,
        "nfe_referenciada": CHAVE,
    })
    assert resp.status_code == 303
    db_session.expire_all()
    assert db_session.query(NFe).filter(NFe.id == nfe.id).first().nfe_referenciada == CHAVE

    resp = await authenticated_client.post(f"/nfe/{nfe.id}/referencia", data={
        "csrf_token": csrf,
        "nfe_referenciada": "",
    })
    assert resp.status_code == 303
    db_session.expire_all()
    assert db_session.query(NFe).filter(NFe.id == nfe.id).first().nfe_referenciada is None


@pytest.mark.asyncio
async def test_referencia_nao_altera_nota_emitida(
    authenticated_client: AsyncClient, db_session: Session, test_empresa
):
    cliente = criar_cliente_teste(db_session)
    nfe = NFe(
        cliente_id=cliente.id, numero=9102, serie=1, status="issued",
        cfop="5916", natureza_operacao="Retorno de conserto",
        valor_total=Decimal("100.00"),
    )
    db_session.add(nfe)
    db_session.commit()
    db_session.refresh(nfe)

    csrf = await _csrf(authenticated_client, "/nfe/emitir/avulsa")
    resp = await authenticated_client.post(f"/nfe/{nfe.id}/referencia", data={
        "csrf_token": csrf,
        "nfe_referenciada": CHAVE,
    })
    assert resp.status_code == 303
    db_session.expire_all()
    assert db_session.query(NFe).filter(NFe.id == nfe.id).first().nfe_referenciada is None


@pytest.mark.asyncio
async def test_formulario_da_os_mostra_campo_de_referencia(
    authenticated_client: AsyncClient, db_session: Session, test_empresa
):
    os_ = _criar_os(db_session)
    resp = await authenticated_client.get(f"/nfe/emitir/os/{os_.id}")
    assert resp.status_code == 200
    assert 'id="nfeRefInput"' in resp.text
    assert 'name="nfe_referenciada"' in resp.text
    # Filtros do seletor (número/fornecedor/chave e período).
    assert 'id="nfeRefBusca"' in resp.text
    assert 'id="nfeRefDataInicio"' in resp.text
    assert 'id="nfeRefDataFim"' in resp.text


@pytest.mark.asyncio
async def test_opcoes_lista_nfe_recebida_da_empresa(
    authenticated_client: AsyncClient, db_session: Session, test_empresa
):
    nota = NFeDistribuida(
        chave_acesso=CHAVE, numero="4475",
        emitente_nome="Fornecedor de Peças",
        emitente_cnpj="01961119000193",
        destinatario_cnpj="12345678000195",
        dh_emi="2026-01-10T10:00:00-04:00",
    )
    db_session.add(nota)
    db_session.commit()

    resp = await authenticated_client.get("/nfe/recebidas/opcoes")
    assert resp.status_code == 200
    opcoes = resp.json()["opcoes"]
    assert any(o["chave"] == CHAVE and o["numero"] == "4475" for o in opcoes)


def _criar_recebida(db_session: Session, chave: str, numero: str, emitente: str,
                    dh_emi: str, emitente_cnpj: str = "01961119000193"):
    nota = NFeDistribuida(
        chave_acesso=chave, numero=numero, emitente_nome=emitente,
        emitente_cnpj=emitente_cnpj, destinatario_cnpj="12345678000195",
        dh_emi=dh_emi,
    )
    db_session.add(nota)
    db_session.commit()
    return nota


def _chave(base: str) -> str:
    assert len(base) <= 44
    return base.ljust(44, "0")


@pytest.mark.asyncio
async def test_opcoes_filtra_por_numero_fornecedor_e_chave(
    authenticated_client: AsyncClient, db_session: Session, test_empresa
):
    chave_a = _chave("35240112345678000195550010000010011000010011")
    chave_b = _chave("35240198765432000195550010000020021000020021")
    _criar_recebida(db_session, chave_a, "1001", "Peças Alpha",
                    "2026-01-10T10:00:00-04:00")
    _criar_recebida(db_session, chave_b, "2002", "Distribuidora Beta",
                    "2026-02-15T10:00:00-04:00")

    async def buscar(**params):
        resp = await authenticated_client.get("/nfe/recebidas/opcoes", params=params)
        assert resp.status_code == 200
        return resp.json()["opcoes"]

    por_numero = await buscar(q="1001")
    assert [o["chave"] for o in por_numero] == [chave_a]

    por_fornecedor = await buscar(q="Beta")
    assert [o["chave"] for o in por_fornecedor] == [chave_b]

    por_chave = await buscar(q=chave_a[-12:])
    assert [o["chave"] for o in por_chave] == [chave_a]


@pytest.mark.asyncio
async def test_opcoes_filtra_por_periodo_e_limite(
    authenticated_client: AsyncClient, db_session: Session, test_empresa
):
    chave_jan = _chave("35240112345678000195550010000030031000030031")
    chave_fev = _chave("35240112345678000195550010000040041000040041")
    _criar_recebida(db_session, chave_jan, "3003", "Fornecedor Janeiro",
                    "2026-01-20T10:00:00-04:00")
    _criar_recebida(db_session, chave_fev, "4004", "Fornecedor Fevereiro",
                    "2026-02-20T10:00:00-04:00")

    async def buscar(**params):
        resp = await authenticated_client.get("/nfe/recebidas/opcoes", params=params)
        assert resp.status_code == 200
        return resp.json()["opcoes"]

    janeiro = await buscar(data_inicio="2026-01-01", data_fim="2026-01-31")
    assert [o["chave"] for o in janeiro] == [chave_jan]

    fevereiro = await buscar(data_inicio="2026-02-01")
    assert [o["chave"] for o in fevereiro] == [chave_fev]

    limitado = await buscar(limite=1)
    assert len(limitado) == 1
