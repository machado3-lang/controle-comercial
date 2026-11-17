"""Pagamento no orcamento: forma/condicao ja na criacao do pedido + PIX.

Regressao: o formulario de novo pedido nao tinha forma de pagamento nem
condicao (so dava para informar depois, editando/finalizando) e o seletor de
formas nao oferecia PIX. O backend tambem so aceitava "a vista" e "a prazo".
"""
import json
import re

import pytest
from httpx import AsyncClient
from sqlalchemy.orm import Session

from models import FormaPagamento, PedidoVenda
from tests.conftest import criar_cliente_teste


async def _csrf(client: AsyncClient, url: str) -> str:
    resp = await client.get(url)
    m = re.search(r'name="csrf_token"\s+value="([^"]+)"', resp.text)
    return m.group(1) if m else "dummy_csrf_token"


@pytest.mark.asyncio
async def test_novo_pedido_tem_forma_e_condicao_de_pagamento(
    authenticated_client: AsyncClient, test_empresa
):
    resp = await authenticated_client.get("/pedidos/novo")
    assert resp.status_code == 200
    html = resp.text
    # Forma de pagamento disponivel ja na criacao, com PIX
    assert 'name="forma_pagamento"' in html
    assert 'value="pix"' in html
    # Condicao de pagamento + parcelamento
    assert 'id="condicaoPagamento"' in html
    assert 'name="num_parcelas"' in html
    assert 'name="intervalo_dias"' in html
    assert 'name="primeiro_vencimento"' in html


@pytest.mark.asyncio
async def test_salvar_pedido_persiste_pix_e_parcelamento(
    authenticated_client: AsyncClient, db_session: Session, test_empresa
):
    cliente = criar_cliente_teste(db_session)
    csrf = await _csrf(authenticated_client, "/pedidos/novo")

    resp = await authenticated_client.post("/pedidos/salvar", data={
        "csrf_token": csrf,
        "cliente_id": str(cliente.id),
        "data": "2026-11-17",
        "forma_pagamento": "pix",
        "num_parcelas": "3",
        "intervalo_dias": "15",
        "primeiro_vencimento": "2026-12-01",
        "itens": json.dumps([]),
    })
    assert resp.status_code == 303

    pedido = db_session.query(PedidoVenda).filter(
        PedidoVenda.cliente_id == cliente.id
    ).first()
    assert pedido is not None
    assert pedido.forma_pagamento == FormaPagamento.PIX
    assert pedido.num_parcelas == 3
    assert pedido.intervalo_dias == 15
    assert pedido.primeiro_vencimento.isoformat() == "2026-12-01"


@pytest.mark.asyncio
async def test_detalhe_pedido_mostra_pix_e_pre_seleciona_faturamento(
    authenticated_client: AsyncClient, db_session: Session, test_empresa
):
    cliente = criar_cliente_teste(db_session)
    pedido = PedidoVenda(
        cliente_id=cliente.id,
        numero="9001",
        forma_pagamento=FormaPagamento.PIX,
        num_parcelas=2,
        intervalo_dias=30,
    )
    db_session.add(pedido)
    db_session.commit()
    db_session.refresh(pedido)

    resp = await authenticated_client.get(f"/pedidos/{pedido.id}")
    assert resp.status_code == 200
    html = resp.text
    assert "PIX" in html
    # A opcao PIX vem marcada no seletor do faturamento
    assert re.search(r'value="pix"\s+selected', html)
