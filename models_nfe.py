from sqlalchemy import Column, Integer, String, Float, Numeric, DateTime, ForeignKey, Text, Date, Boolean
from sqlalchemy.orm import relationship
from datetime import datetime
from database import Base


class NFe(Base):
    __tablename__ = "nfe"
    id = Column(Integer, primary_key=True)
    pedido_id = Column(Integer, ForeignKey("pedidos_venda.id"), nullable=True, index=True)
    os_id = Column(Integer, ForeignKey("ordens_servico.id"), nullable=True, index=True)
    consolidacao_id = Column(Integer, ForeignKey("pedidos_consolidados.id"), nullable=True, index=True)
    cliente_id = Column(Integer, ForeignKey("clientes.id"), nullable=True, index=True)
    origem = Column(String(20), default="avulsa", nullable=False)  # "pedido", "os", "consolidacao", "assinatura", "importada" ou "avulsa"
    numero = Column(Integer, nullable=False)
    serie = Column(Integer, nullable=False, default=1)
    chave_acesso = Column(String(50), nullable=True)
    # Chave (44 posicoes) da NF-e de remessa que esta nota referencia no
    # cabecalho (<ide><NFref><refNFe>). Usada no retorno de mercadoria recebida
    # para conserto (CFOP 5916/6916, finalidade normal). Fica NULL nas notas
    # que nao referenciam outra NF-e.
    nfe_referenciada = Column(String(44), nullable=True)
    protocolo = Column(String(50), nullable=True)
    destinatario_nome = Column(String(200), nullable=True)
    destinatario_cpf_cnpj = Column(String(20), nullable=True)
    invoice_id = Column(String(50), nullable=True, unique=True)
    status = Column(String(20), default="pendente", index=True)
    modelo = Column(Integer, default=55)
    natureza_operacao = Column(String(100), default="Venda de mercadoria")
    cfop = Column(String(4), nullable=True)
    data_emissao = Column(DateTime, nullable=True)
    data_saida = Column(DateTime, nullable=True)
    finalidade = Column(String(30), default="normal")
    indicador_presenca = Column(Integer, default=1)
    forma_pagamento = Column(String(20), nullable=True)  # dinheiro/pix/boleto/cartao_credito/...
    observacoes = Column(Text, nullable=True)  # informações complementares (infCpl do XML)
    # Suprime o texto "Total aproximado de tributos (Lei 12.741/IBPT)" das
    # informacoes complementares. Remessa/retorno/consignacao nao e venda, entao
    # o texto nao incide; fica ligado por padrao nesses CFOPs e o usuario pode
    # desligar nota a nota.
    suprimir_ibpt = Column(Boolean, default=False, nullable=False)
    # Modalidade de frete (grupo transp/modFrete da NF-e):
    # 0=CIF(Remetente) 1=FOB(Destinatário) 2=Terceiros 3=Próprio remetente
    # 4=Próprio destinatário 9=Sem ocorrência de transporte
    modalidade_frete = Column(Integer, default=9, nullable=False)
    valor_frete = Column(Numeric(12, 2), default=0)
    transportadora_id = Column(Integer, ForeignKey("transportadoras.id"), nullable=True, index=True)
    valor_total = Column(Numeric(12, 2), default=0)
    base_calculo = Column(Numeric(12, 2), default=0)
    valor_icms = Column(Numeric(12, 2), default=0)
    xml_path = Column(String(500), nullable=True)
    xml_text = Column(Text, nullable=True)
    pdf_path = Column(String(500), nullable=True)
    mensagem_retorno = Column(Text, nullable=True)
    aliquota_federal = Column(Numeric(7, 4), default=0.0)
    aliquota_estadual = Column(Numeric(7, 4), default=0.0)
    created_at = Column(DateTime, default=datetime.now)
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now)
    email_enviado = Column(Boolean, default=False)
    data_envio_email = Column(DateTime, nullable=True)

    pedido = relationship("PedidoVenda", back_populates="nfes")
    os = relationship("OrdemServico", back_populates="nfes")
    cliente = relationship("Cliente", back_populates="nfes")
    consolidacao = relationship("PedidoConsolidado", back_populates="nfes")
    itens = relationship("NFeItem", back_populates="nfe", cascade="all, delete-orphan")
    cartas_correcao = relationship("NFeCartaCorrecao", back_populates="nfe", cascade="all, delete-orphan")
    transportadora = relationship("Transportadora")


class NFeItem(Base):
    __tablename__ = "nfe_itens"
    id = Column(Integer, primary_key=True)
    nfe_id = Column(Integer, ForeignKey("nfe.id"), nullable=False, index=True)
    produto_id = Column(Integer, ForeignKey("produtos.id"), nullable=True, index=True)
    variacao_id = Column(Integer, ForeignKey("produto_variacoes.id"), nullable=True, index=True)
    item_pai_id = Column(Integer, ForeignKey("nfe_itens.id"), nullable=True, index=True)
    descricao = Column(Text, nullable=False)
    ncm = Column(String(10), nullable=True)
    cfop = Column(String(4), nullable=True)
    unidade = Column(String(6), default="UN")
    quantidade = Column(Numeric(12, 2), nullable=False)
    preco_unitario = Column(Numeric(12, 2), nullable=False)
    total = Column(Numeric(12, 2), nullable=False)
    desconto = Column(Numeric(12, 2), default=0)  # vDesc do item (não entra no preço unitário)
    # Tributação enviada à NotaAS (grupo det/impostos)
    cst = Column(String(2), nullable=True)
    csosn = Column(String(3), nullable=True)
    aliquota_icms = Column(Numeric(5, 2), nullable=True)
    aliquota_pis = Column(Numeric(5, 2), nullable=True)
    aliquota_cofins = Column(Numeric(5, 2), nullable=True)
    cest = Column(String(7), nullable=True)
    codigo_beneficio_fiscal = Column(String(10), nullable=True)
    
    nfe = relationship("NFe", back_populates="itens")
    produto = relationship("Produto", back_populates="itens_nfe")
    variacao = relationship("ProdutoVariacao")


class NFeCartaCorrecao(Base):
    """Carta de Correção Eletrônica (CC-e) enviada à SEFAZ via NotaAs.

    Cada registro é uma correção síncrona aplicada a uma NF-e já autorizada
    (status='issued'). A sequência (1, 2, 3...) é incremental por nota.
    """
    __tablename__ = "nfe_cartas_correcao"
    id = Column(Integer, primary_key=True)
    nfe_id = Column(Integer, ForeignKey("nfe.id"), nullable=False, index=True)
    sequencia = Column(Integer, nullable=False)
    correcao = Column(Text, nullable=False)
    protocolo = Column(String(50), nullable=True)
    chave_acesso = Column(String(50), nullable=True)
    status = Column(String(20), default="pendente", index=True)  # pendente/issued/error
    mensagem_retorno = Column(Text, nullable=True)
    data_hora = Column(DateTime, default=datetime.now)
    nfe = relationship("NFe", back_populates="cartas_correcao")


class NFSe(Base):
    __tablename__ = "nfse"
    id = Column(Integer, primary_key=True)
    pedido_id = Column(Integer, ForeignKey("pedidos_venda.id"), nullable=True, index=True)
    os_id = Column(Integer, ForeignKey("ordens_servico.id"), nullable=True, index=True)
    consolidacao_id = Column(Integer, ForeignKey("pedidos_consolidados.id"), nullable=True, index=True)
    cliente_id = Column(Integer, ForeignKey("clientes.id"), nullable=True, index=True)
    assinatura_id = Column(Integer, ForeignKey("assinaturas.id", use_alter=True), nullable=True, index=True)
    numero = Column(String(50))
    codigo_verificacao = Column(String(100))
    chave_acesso = Column(String(100), unique=True)
    data_emissao = Column(DateTime)
    status = Column(String(20), default="pendente", index=True)
    forma_pagamento = Column(String(20), nullable=True)  # dinheiro/pix/boleto/cartao_credito/avista...
    xml_path = Column(String(500))
    xml_text = Column(Text, nullable=True)
    pdf_path = Column(String(500))
    mensagem_retorno = Column(Text)
    valor_total = Column(Numeric(12, 2))
    created_at = Column(DateTime, default=datetime.now)
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now)
    natureza_operacao = Column(String(100))
    regime_especial = Column(String(100))
    municipio_codigo = Column(String(10))
    municipio_nome = Column(String(100))
    protocolo = Column(String(50), nullable=True)
    iss_retido = Column(Boolean, default=False)
    aliquota_iss = Column(Numeric(7, 4), default=2.0)
    aliquota_federal = Column(Numeric(7, 4), default=0.0)
    aliquota_estadual = Column(Numeric(7, 4), default=0.0)
    aliquota_municipal = Column(Numeric(7, 4), default=0.0)
    observacoes = Column(Text, default="")
    origem = Column(String(20), default="avulsa", nullable=False)
    tomador_nome = Column(String(200), nullable=True)
    tomador_cpf_cnpj = Column(String(20), nullable=True)
    email_enviado = Column(Boolean, default=False)
    data_envio_email = Column(DateTime, nullable=True)
    numero_dps = Column(Integer, nullable=True)
    serie_dps = Column(Integer, nullable=True)

    pedido = relationship("PedidoVenda", back_populates="nfse")
    consolidacao = relationship("PedidoConsolidado", back_populates="nfse")
    cliente = relationship("Cliente", back_populates="nfses")
    os = relationship("OrdemServico", back_populates="nfses")
    itens = relationship("NFSeItem", back_populates="nfse", cascade="all, delete-orphan")
    contas_receber = relationship("ContaReceber", back_populates="nfse")
    assinaturas = relationship("Assinatura", back_populates="nfse",
                               foreign_keys="[Assinatura.nfse_id]")
    assinatura = relationship("Assinatura", back_populates="nfses",
                              foreign_keys="[NFSe.assinatura_id]")

    @property
    def valor_liquido(self):
        """Valor efetivo a receber: bruto menos ISS retido (quando o tomador retém).

        Usado na geracao de cobranca (ContaReceber) para que o cliente seja
        cobrado do valor liquido e nao do bruto quando ha ISS retido.
        """
        from decimal import Decimal
        bruto = Decimal(str(self.valor_total or 0))
        if self.iss_retido:
            aliquota = Decimal(str(self.aliquota_iss or 0)) / Decimal("100")
            return (bruto * (Decimal("1") - aliquota)).quantize(Decimal("0.01"))
        return bruto


class NFSeItem(Base):
    __tablename__ = "nfse_itens"
    id = Column(Integer, primary_key=True)
    nfse_id = Column(Integer, ForeignKey("nfse.id"), index=True)
    produto_id = Column(Integer, ForeignKey("produtos.id"), index=True)
    variacao_id = Column(Integer, ForeignKey("produto_variacoes.id"), nullable=True, index=True)
    descricao = Column(Text)
    quantidade = Column(Numeric(12, 2))
    valor_unitario = Column(Numeric(12, 2))
    valor_total = Column(Numeric(12, 2))
    codigo_servico = Column(String(20))
    tributacao_municipal = Column(String(20))
    
    nfse = relationship("NFSe", back_populates="itens")
    produto = relationship("Produto", back_populates="itens_nfse")
    variacao = relationship("ProdutoVariacao")


class NFSeRecebida(Base):
    """NFSe recebida (somos o tomador/prestador de serviço contratado).
    Mantida em tabela própria, separada das emitidas, para controle de
    despesas/fornecedores e escrituração (SPED)."""
    __tablename__ = "nfse_recebida"
    id = Column(Integer, primary_key=True)
    chave_acesso = Column(String(100), unique=True)
    numero = Column(String(50))
    codigo_verificacao = Column(String(100))
    data_emissao = Column(DateTime)
    valor_total = Column(Numeric(12, 2))
    status = Column(String(20), default="autorizada", index=True)
    xml_text = Column(Text, nullable=True)
    emitente_nome = Column(String(200))
    emitente_cnpj = Column(String(20))
    fornecedor_id = Column(Integer, ForeignKey("fornecedores.id"), nullable=True, index=True)
    origem = Column(String(20), default="adn")
    cancelada = Column(Boolean, default=False)
    created_at = Column(DateTime, default=datetime.now)
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now)
    fornecedor = relationship("Fornecedor", back_populates="nfse_recebidas")