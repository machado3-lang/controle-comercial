import logging
import os
import json
from typing import Optional
import re
import secrets
from decimal import Decimal, ROUND_HALF_UP
from datetime import datetime, date
from fastapi import APIRouter, Depends, Request, Form, Query, HTTPException, UploadFile, File
from fastapi.responses import RedirectResponse, Response, JSONResponse
from sqlalchemy.orm import Session, joinedload
from sqlalchemy import desc, String, or_, func

from database import get_db
from models import (Cliente, Empresa, PedidoVenda, PedidoVendaItem,
                    StatusPedido, Produto, OrdemServico, CfopNatureza,
                    ContaReceber, PedidoConsolidado, PedidoConsolidadoItem,
                    StatusConta)
from models_nfe import NFe, NFeItem, NFSe, NFSeItem, NFeCartaCorrecao
from services.nfe_notaas import (
    emitir_nfe, consultar_status, baixar_pdf, baixar_xml,
    cancelar_nfe, montar_payload_nfe, explodir_itens,
    explodir_itens_consolidacao, consultar_municipios,
    carta_correcao_nfe, _limpar_doc, cfop_nao_venda, normalizar_chave_nfe
)
from services.numeracao import (
    proximo_numero_nfe, reconciliar_numero_nfe, reverter_numero_nfe,
)
from services.guarda_faturamento import bloqueio_faturamento
from services.parcelamento import forma_pagamento_str

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/nfe", tags=["NFe"])

from app.core.config import settings
UPLOAD_DIR = os.path.join(settings.UPLOAD_DIR, "nfe")
os.makedirs(UPLOAD_DIR, exist_ok=True)

# <infCpl> aceita 5000 caracteres no layout NFe. A observacao da OS e copiada
# para la junto com o texto de tributos IBPT (services/nfe_notaas.py), entao o
# corte fica abaixo do limite para os dois caberem.
_LIMITE_OBSERVACAO_NFE = 4000


def _resolver_suprimir_ibpt(valor, cfop, empresa) -> bool:
    """Resolve o checkbox do IBPT para chamada HTTP ou direta.

    Na requisicao o FastAPI entrega None (campo ausente) ou bool. Em chamadas
    diretas (testes/uso interno) o default pode vir como objeto Form; nesse
    caso caímos na regra automatica por CFOP.
    """
    if isinstance(valor, bool):
        return valor
    cfop_str = cfop if isinstance(cfop, str) else None
    cfop_padrao = getattr(empresa, "cfop_padrao", None)
    return cfop_nao_venda(cfop_str or cfop_padrao or "5102")


def _resolver_nfe_referenciada(valor):
    """Normaliza a chave da NF-e referenciada.

    Devolve (chave, erro). Erro e uma mensagem pronta para a tela; a chave fica
    None quando o campo vem vazio. Nao bloqueia notas sem referencia.

    Em chamadas diretas (testes/uso interno) o default de `Form("")` pode
    chegar como objeto Form; nesse caso equivale a campo vazio.
    """
    if not isinstance(valor, str):
        return None, None
    try:
        return normalizar_chave_nfe(valor), None
    except ValueError as e:
        return None, str(e)


def _proximo_numero(empresa: Empresa, db: Session) -> int:
    return proximo_numero_nfe(db, empresa)


def _get_messages(request):
    messages = []
    msg = request.session.get("message", None)
    if msg:
        if isinstance(msg, dict):
            messages.append(msg)
        else:
            messages.append({"tipo": "success", "texto": msg})
    err = request.session.get("error", None)
    if err:
        messages.append({"tipo": "danger", "texto": err})
    return messages


def _extrair_erro_nfe(data):
    """Extrai um motivo legível da SEFAZ/NotaAS a partir do dict retornado
    (cStat, xMotivo, protocolo, mensagem). Retorna string ou None."""
    if not isinstance(data, dict):
        return None
    cstat = data.get("cStat") or data.get("cstat")
    # cStat 100 = autorizado pela SEFAZ: não é erro.
    if cstat in (100, "100"):
        return None
    status = data.get("status")
    # xMotivo/motivo são a mensagem real da SEFAZ (ex.: "Data de vencimento da
    # parcela ... menor que Data de Emissao"). `message`/`errorMessage` costumam
    # ser textos genéricos do NotaAS ("A emissão desta NF-e falhou...") e só
    # devem ser usados quando não houver o motivo específico.
    msg = (data.get("xMotivo") or data.get("motivo") or data.get("xMotivoAutorizacao")
           or data.get("errorMessage") or data.get("message")
           or data.get("mensagem"))
    protocolo = (data.get("protocolo") or data.get("nProt")
                or data.get("nProtAutorizacao") or data.get("chaveAcesso"))
    partes = []
    if cstat:
        partes.append(f"cStat: {cstat}")
    if msg:
        partes.append(str(msg))
    if status and status not in ("issued", "queued", "processing"):
        partes.append(f"status: {status}")
    if protocolo and protocolo not in partes:
        partes.append(f"protocolo: {protocolo}")
    if not partes:
        for chave in ("erros", "erro", "errors", "errosList"):
            lista = data.get(chave)
            if isinstance(lista, list) and lista:
                sub = "; ".join(
                    str(e.get("mensagem") or e.get("message") or e)
                    for e in lista if isinstance(e, dict)
                )
                if sub:
                    partes.append(sub)
                break
    return " | ".join(partes) if partes else None


def _agora_local(empresa) -> datetime:
    from datetime import timezone, timedelta
    offset = int(empresa.fuso_horario if empresa and empresa.fuso_horario is not None else -4)
    return datetime.now(timezone(timedelta(hours=offset))).replace(tzinfo=None)


def _salvar_xml_nfe(empresa, nfe, db):
    if not nfe.invoice_id or nfe.xml_path:
        return
    try:
        xml_text = baixar_xml(empresa, nfe.invoice_id)
        xml_filename = f"nfe_{nfe.numero}.xml"
        xml_path = f"static/uploads/nfe/{xml_filename}"
        os.makedirs(os.path.dirname(xml_path), exist_ok=True)
        with open(xml_path, 'w', encoding='utf-8') as f:
            f.write(xml_text)
        nfe.xml_path = f"/{xml_path.replace(os.sep, '/')}"
        nfe.xml_text = xml_text
        db.commit()
    except Exception as e:
        logger.warning(f"Erro ao salvar XML NFe #{nfe.id}: {e}")


def _parse_datetime_sefaz(texto):
    """Converte dhEmi/dhSaiEnt ("2026-11-05T16:53:00-03:00") em datetime naive local."""
    if not texto:
        return None
    valor = str(texto).strip().replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(valor).replace(tzinfo=None)
    except (TypeError, ValueError):
        return None


def _aplicar_datas_do_xml(nfe) -> bool:
    """Grava dhEmi/dhSaiEnt autorizados no XML na NFe (banco = documento fiscal)."""
    xml = nfe.xml_text or ""
    if not xml:
        return False
    alterou = False
    m_emi = re.search(r"<dhEmi>([^<]+)</dhEmi>", xml)
    if m_emi:
        dt = _parse_datetime_sefaz(m_emi.group(1))
        if dt and nfe.data_emissao != dt:
            nfe.data_emissao = dt
            alterou = True
    m_sai = re.search(r"<dhSaiEnt>([^<]+)</dhSaiEnt>", xml)
    if m_sai:
        dt = _parse_datetime_sefaz(m_sai.group(1))
        if dt and nfe.data_saida != dt:
            nfe.data_saida = dt
            alterou = True
    return alterou


def _sincronizar_nfe_autorizada(db: Session, empresa, nfe):
    """Apos autorizar, alinha numero/serie/datas com a chave e o XML da SEFAZ.

    O numero e reconciliado ANTES de salvar o XML (o arquivo leva o numero
    correto) e antes de gerar cobranca/boleto, para o documento do boleto sair
    com o numero que a SEFAZ autorizou.
    """
    try:
        reconciliar_numero_nfe(db, empresa, nfe)
    except Exception as e:
        logger.warning("Falha ao reconciliar numero da NFe #%s: %s", nfe.id, e)
    _salvar_xml_nfe(empresa, nfe, db)
    try:
        _aplicar_datas_do_xml(nfe)
    except Exception as e:
        logger.warning("Falha ao aplicar datas do XML da NFe #%s: %s", nfe.id, e)


STATUS_LABELS = {
    "rascunho": "Rascunho",
    "pendente": "Pendente",
    "queued": "Na fila",
    "processing": "Processando",
    "issued": "Autorizada",
    "error": "Erro",
    "cancelled": "Cancelada",
}

# Modalidade de frete (modFrete) — espelha o padrão do Bling/SEFAZ.
FRETE_LABELS = {
    0: "0 - Frete por conta do Remetente (CIF)",
    1: "1 - Frete por conta do Destinatário (FOB)",
    2: "2 - Frete por conta de Terceiros",
    3: "3 - Transporte Próprio do Remetente",
    4: "4 - Transporte Próprio do Destinatário",
    9: "9 - Sem ocorrência de Transporte",
}


@router.get("/cfop")
def listar_cfop(request: Request, db: Session = Depends(get_db)):
    empresa = db.query(Empresa).first()
    cfop_list = db.query(CfopNatureza).order_by(CfopNatureza.cfop).all()
    messages = _get_messages(request)
    return request.app.state.templates.TemplateResponse(request, 
        "nfe/cfop.html",
        {"request": request, "empresa": empresa,
         "cfop_list": cfop_list, "messages": messages}
    )


@router.get("/cfop/buscar")
def buscar_cfop(
    request: Request, db: Session = Depends(get_db),
    q: str = Query(""),
):
    if not q:
        return JSONResponse({"results": []})
    results = db.query(CfopNatureza).filter(
        CfopNatureza.cfop.ilike(f"%{q}%")
    ).order_by(CfopNatureza.cfop).limit(20).all()
    return JSONResponse({"results": [{"id": r.id, "cfop": r.cfop, "natureza": r.natureza} for r in results]})


@router.post("/cfop/salvar")
def salvar_cfop(
    request: Request, db: Session = Depends(get_db),
    cfop: str = Form(...),
    natureza: str = Form(...),
    id: int = Form(0),
):
    if id:
        reg = db.query(CfopNatureza).filter(CfopNatureza.id == id).first()
        if reg:
            reg.cfop = cfop
            reg.natureza = natureza
    else:
        existing = db.query(CfopNatureza).filter(CfopNatureza.cfop == cfop).first()
        if existing:
            existing.natureza = natureza
        else:
            db.add(CfopNatureza(cfop=cfop, natureza=natureza))
    db.commit()
    return JSONResponse({"success": True})


@router.post("/cfop/excluir")
def excluir_cfop(
    request: Request, db: Session = Depends(get_db),
    id: int = Form(...),
):
    cfop = db.query(CfopNatureza).filter(CfopNatureza.id == id).first()
    if cfop:
        db.delete(cfop)
        db.commit()
    return JSONResponse({"success": True})


@router.get("/")
def listar_nfe(
    request: Request, db: Session = Depends(get_db),
    status: str = Query(""), busca: str = Query(""),
    data_inicio: str = Query(""), data_fim: str = Query(""),
    sort: str = Query("id"), ordem: str = Query("desc"),
    page: int = Query(1, ge=1), per_page: int = Query(20, ge=10, le=100),
    page_sefaz: int = Query(1, ge=1), per_page_sefaz: int = Query(20, ge=5, le=100),
):
    from datetime import timedelta
    empresa = db.query(Empresa).first()
    query = db.query(NFe).options(
        joinedload(NFe.pedido), joinedload(NFe.os), joinedload(NFe.itens),
        joinedload(NFe.cliente),
    )
    if status:
        query = query.filter(NFe.status == status)
    if data_inicio:
        try:
            dt_ini = datetime.strptime(data_inicio, '%Y-%m-%d')
            query = query.filter(NFe.data_emissao >= dt_ini)
        except ValueError:
            pass
    if data_fim:
        try:
            dt_fim = datetime.strptime(data_fim, '%Y-%m-%d') + timedelta(days=1)
            query = query.filter(NFe.data_emissao < dt_fim)
        except ValueError:
            pass
    if busca:
        query = query.filter(
            NFe.numero.cast(String).ilike(f"%{busca}%") |
            NFe.cliente.has(Cliente.nome.ilike(f"%{busca}%")) |
            NFe.cliente.has(Cliente.fantasia.ilike(f"%{busca}%")) |
            NFe.cliente.has(Cliente.cpf_cnpj.ilike(f"%{busca}%"))
        )
    from sqlalchemy import asc as sql_asc
    order_func = desc if ordem == "desc" else sql_asc
    total_count = query.count()
    if sort == "cliente":
        query = query.outerjoin(Cliente, NFe.cliente_id == Cliente.id)
        notas = query.order_by(order_func(Cliente.nome), NFe.id).all()
    else:
        sort_col = getattr(NFe, sort, NFe.id)
        notas = query.order_by(order_func(sort_col), NFe.id).all()
    total_pages = max(1, (total_count + per_page - 1) // per_page)
    page = min(page, total_pages)
    start = (page - 1) * per_page
    notas = notas[start:start + per_page]
    # Carrega NFe distribuídas do banco local
    from models import NFeDistribuida
    cnpj_clean = re.sub(r'\D', '', empresa.cnpj) if empresa and empresa.cnpj else ''
    todas_dist = db.query(NFeDistribuida).order_by(NFeDistribuida.nsu.desc()).all()
    dist_emitidas = []
    dist_recebidas = []
    vistos = set()
    for n in todas_dist:
        if n.chave_acesso in vistos: continue
        vistos.add(n.chave_acesso)
        emit_clean = re.sub(r'\D', '', n.emitente_cnpj or '')
        dest_clean = re.sub(r'\D', '', n.destinatario_cnpj or '')
        info = {
            'chaveAcesso': n.chave_acesso, 'numero': n.numero,
            'dhEmi': n.dh_emi, 'valor': n.valor,
            'emitente_nome': n.emitente_nome, 'emitente_cnpj': n.emitente_cnpj,
            'destinatario_nome': n.destinatario_nome, 'destinatario_cnpj': n.destinatario_cnpj,
        }
        if emit_clean == cnpj_clean:
            info['tipo'] = 'emitida'
            dist_emitidas.append(info)
        elif dest_clean == cnpj_clean:
            info['tipo'] = 'recebida'
            dist_recebidas.append(info)

    # Inclui NFes emitidas localmente como 'emitidas'
    for n in db.query(NFe).options(joinedload(NFe.cliente)).filter(
        NFe.status.in_(['issued', 'cancelled']),
        NFe.chave_acesso.isnot(None),
    ).all():
        if n.chave_acesso in vistos:
            continue
        vistos.add(n.chave_acesso)
        dh_emi = n.data_emissao.strftime('%Y-%m-%dT%H:%M:%S') if n.data_emissao else ''
        dist_emitidas.append({
            'chaveAcesso': n.chave_acesso, 'numero': str(n.numero),
            'dhEmi': dh_emi, 'valor': n.valor_total,
            'emitente_nome': empresa.razao_social, 'emitente_cnpj': empresa.cnpj,
            'destinatario_nome': n.cliente.nome if n.cliente else '',
            'destinatario_cnpj': n.cliente.cpf_cnpj if n.cliente else '',
        })
    # Aplica ordenação nas listas da SEFAZ conforme params sort/ordem
    def _sort_key(item):
        if sort == "contraparte":
            return (item.get('emitente_nome') or item.get('destinatario_nome') or '').lower()
        elif sort == "numero":
            v = item.get('numero') or ''
            return int(v) if v.isdigit() else v
        elif sort == "valor":
            return item.get('valor') or 0
        else:
            return item.get('dhEmi') or ''
    rev = ordem == "desc"
    dist_emitidas.sort(key=_sort_key, reverse=rev)
    dist_recebidas.sort(key=_sort_key, reverse=rev)
    return request.app.state.templates.TemplateResponse(request, 
        "nfe/lista.html",
        {"request": request, "notas": notas, "status": status, "busca": busca,
         "data_inicio": data_inicio, "data_fim": data_fim,
         "messages": _get_messages(request), "empresa": empresa,
         "STATUS_LABELS": STATUS_LABELS,
         "sort": sort, "ordem": ordem,
         "page": page, "per_page": per_page, "total_pages": total_pages, "total_count": total_count,
         "page_sefaz": page_sefaz, "per_page_sefaz": per_page_sefaz,
         "dist_notas": dist_emitidas + dist_recebidas,
         "dist_emitidas": dist_emitidas, "dist_recebidas": dist_recebidas}
    )


@router.get("/recebidas")
def listar_nfe_recebidas(
    request: Request, db: Session = Depends(get_db),
    data_inicio: str = Query(""), data_fim: str = Query(""),
    busca: str = Query(""), page: int = Query(1),
    ordenar: str = Query("dhEmi"), direcao: str = Query("desc"),
    vincular: int = Query(0),
):
    """Lista as NFe recebidas (somos o destinatário) via SEFAZ, com filtros, ordenação e paginação."""
    from models import NFeDistribuida
    empresa = db.query(Empresa).first()

    # Auto-vínculo após cadastrar o fornecedor a partir da NF-e (fluxo do cadastro)
    if vincular:
        nfe_vinc = db.query(NFeDistribuida).filter(NFeDistribuida.id == vincular).first()
        if nfe_vinc:
            fornecedor = _resolver_fornecedor_nfe_recebida(db, nfe_vinc)
            if fornecedor:
                nfe_vinc.fornecedor_id = fornecedor.id
                db.commit()
                request.session["message"] = f"Fornecedor '{fornecedor.nome}' cadastrado e vinculado à NFe {nfe_vinc.numero}."
        return RedirectResponse(url="/nfe/recebidas", status_code=303)
    cnpj_clean = re.sub(r'\D', '', empresa.cnpj) if empresa and empresa.cnpj else ''
    todas = db.query(NFeDistribuida).all()
    recebidas = []
    for n in todas:
        dest_clean = re.sub(r'\D', '', n.destinatario_cnpj or '')
        emit_clean = re.sub(r'\D', '', n.emitente_cnpj or '')
        if dest_clean == cnpj_clean and emit_clean != cnpj_clean:
            recebidas.append(n)
    if busca:
        busca_l = busca.lower()
        recebidas = [n for n in recebidas if (
            (n.numero or '').lower().find(busca_l) >= 0 or
            (n.emitente_nome or '').lower().find(busca_l) >= 0 or
            (n.emitente_cnpj or '').lower().find(busca_l) >= 0
        )]
    if data_inicio:
        recebidas = [n for n in recebidas if (n.dh_emi or '')[:10] >= data_inicio]
    if data_fim:
        recebidas = [n for n in recebidas if (n.dh_emi or '')[:10] <= data_fim]

    def _sort_key(item):
        if ordenar == "emitente_nome":
            return (item.emitente_nome or '').lower()
        elif ordenar == "numero":
            v = item.numero or ''
            return int(v) if v.isdigit() else 0
        elif ordenar == "valor":
            return float(item.valor or 0)
        return item.dh_emi or ''
    recebidas.sort(key=_sort_key, reverse=(direcao == "desc"))

    per_page = 25
    total = len(recebidas)
    total_pages = max(1, (total + per_page - 1) // per_page)
    page = max(1, min(page, total_pages))
    pagina = recebidas[(page - 1) * per_page: (page - 1) * per_page + per_page]

    return request.app.state.templates.TemplateResponse(request,
        "nfe/recebidas.html",
        {"request": request, "recebidas": pagina, "busca": busca,
         "data_inicio": data_inicio, "data_fim": data_fim, "page": page,
         "total_pages": total_pages, "total": total, "per_page": per_page,
         "ordenar": ordenar, "direcao": direcao,
         "messages": _get_messages(request), "empresa": empresa,
         "STATUS_LABELS": STATUS_LABELS}
    )


@router.get("/recebidas/opcoes")
def opcoes_nfe_recebida_referencia(
    request: Request, db: Session = Depends(get_db),
    q: str = Query(""), data_inicio: str = Query(""), data_fim: str = Query(""),
    limite: int = Query(100, ge=1, le=300),
):
    """Lista NF-e recebidas para o seletor da chave referenciada.

    Usado pelos formularios de emissao (OS/avulsa) e pela previa. Retorna as
    notas em que a empresa aparece como destinataria (remessa recebida),
    excluindo as emitidas pela propria empresa. A chave manual continua
    disponivel para os casos em que a nota nao esta na distribuicao DF-e.

    Filtros opcionais (para o historico crescer sem virar uma lista enorme):
    `q` busca por numero, emitente/fornecedor, CNPJ ou chave; `data_inicio` e
    `data_fim` limitam pela data de emissao (AAAA-MM-DD).
    """
    from models import NFeDistribuida
    empresa = db.query(Empresa).first()
    cnpj_empresa = _limpar_doc(getattr(empresa, "cnpj", None)) if empresa else None

    consulta = db.query(NFeDistribuida)
    termo = (q or "").strip()
    if termo:
        padrao = f"%{termo}%"
        termo_chave = "".join(ch for ch in termo.upper() if ch.isalnum())
        consulta = consulta.filter(or_(
            NFeDistribuida.numero.ilike(padrao),
            NFeDistribuida.emitente_nome.ilike(padrao),
            NFeDistribuida.emitente_cnpj.ilike(padrao),
            NFeDistribuida.chave_acesso.ilike(f"%{termo_chave}%"),
        ))

    # dh_emi e armazenado como texto ISO (ex.: 2026-01-10T10:00:00-04:00).
    # Comparar apenas os 10 primeiros caracteres evita depender do fuso/hora.
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", data_inicio or ""):
        consulta = consulta.filter(
            func.substr(NFeDistribuida.dh_emi, 1, 10) >= data_inicio
        )
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", data_fim or ""):
        consulta = consulta.filter(
            func.substr(NFeDistribuida.dh_emi, 1, 10) <= data_fim
        )

    notas = consulta.order_by(
        NFeDistribuida.dh_emi.desc(), NFeDistribuida.id.desc()
    ).limit(500).all()

    opcoes = []
    for n in notas:
        emit = _limpar_doc(n.emitente_cnpj)
        dest = _limpar_doc(n.destinatario_cnpj)
        if cnpj_empresa:
            if emit and emit == cnpj_empresa:
                continue
            if dest and dest != cnpj_empresa:
                continue
        try:
            chave = normalizar_chave_nfe(n.chave_acesso)
        except ValueError:
            continue
        if not chave:
            continue
        opcoes.append({
            "chave": chave,
            "numero": str(n.numero or ""),
            "emitente": n.emitente_nome or "",
            "data": (n.dh_emi or "")[:10],
            "valor": float(n.valor or 0),
        })
        if len(opcoes) >= limite:
            break

    return JSONResponse({"opcoes": opcoes})


@router.post("/recebidas/importar-xml")
def importar_nfe_recebida_xml(request: Request, db: Session = Depends(get_db), xml_file: UploadFile = File(...)):
    """Importa um XML de NF-e de compra (somos destinatário) para a seção de recebidas."""
    from services.nfe_distribuicao import NFeDistribuicaoService
    empresa = db.query(Empresa).first()
    if not empresa:
        request.session["error"] = "Empresa não configurada"
        return RedirectResponse(url="/nfe/recebidas", status_code=303)
    try:
        xml_str = xml_file.file.read().decode('utf-8')
        service = NFeDistribuicaoService(empresa, db=db)
        resultado = service.importar_xml(xml_str)
        request.session["message"] = f"NFe {resultado.get('numero')} importada como recebida."
    except Exception as e:
        request.session["error"] = f"Erro ao importar XML: {str(e)[:200]}"
    return RedirectResponse(url="/nfe/recebidas", status_code=303)


def _resolver_fornecedor_nfe_recebida(db, nfe_dist, criar=False):
    """Busca o Fornecedor da NFe recebida pelo CNPJ do emitente.

    Por padrao apenas BUSCA (nao cria). Se `criar=True` e o emitente for valido
    mas ainda nao cadastrado, cria um registro minimo (uso legado/fallback).
    A busca por CNPJ usa a versao NORMALIZADA (apenas digitos) para tolerar
    diferencas de formatacao (com/sem pontuacao) entre a nota e o cadastro.
    Retorna o Fornecedor ou None.
    """
    from models import Fornecedor
    empresa = db.query(Empresa).first()
    cnpj_empresa = re.sub(r'\D', '', empresa.cnpj) if empresa and empresa.cnpj else ''
    cnpj_emit = re.sub(r'\D', '', nfe_dist.emitente_cnpj or '')
    if not cnpj_emit or cnpj_emit == cnpj_empresa:
        return None
    for f in db.query(Fornecedor).filter(Fornecedor.cpf_cnpj.isnot(None), Fornecedor.cpf_cnpj != "").all():
        if re.sub(r'\D', '', f.cpf_cnpj or '') == cnpj_emit:
            return f
    fornecedor = None
    if criar:
        fornecedor = Fornecedor(nome=nfe_dist.emitente_nome or 'Fornecedor', cpf_cnpj=nfe_dist.emitente_cnpj)
        db.add(fornecedor)
        db.flush()
    return fornecedor


def _emitente_valido_nfe_recebida(db, nfe_dist) -> bool:
    """True quando o emitente tem CNPJ valido e nao e a propria empresa."""
    empresa = db.query(Empresa).first()
    cnpj_empresa = re.sub(r'\D', '', empresa.cnpj) if empresa and empresa.cnpj else ''
    cnpj_emit = re.sub(r'\D', '', nfe_dist.emitente_cnpj or '')
    return bool(cnpj_emit) and cnpj_emit != cnpj_empresa


def _url_cadastro_fornecedor_nfe(nfe_dist) -> str:
    """Monta a URL do cadastro de fornecedor pre-preenchido com dados do XML."""
    from urllib.parse import urlencode
    from services.nfe_distribuicao import extrair_emitente_nfe
    dados = extrair_emitente_nfe(nfe_dist.xml) if nfe_dist.xml else {}
    # Fallback para os campos ja persistidos quando o XML nao esta disponivel
    if not dados.get("nome"):
        dados["nome"] = nfe_dist.emitente_nome or ""
    if not dados.get("cpf_cnpj"):
        dados["cpf_cnpj"] = nfe_dist.emitente_cnpj or ""
        if dados["cpf_cnpj"]:
            dados["tipo_pessoa"] = "juridica" if len(re.sub(r'\D', '', dados["cpf_cnpj"])) > 11 else "fisica"
    params = {k: v for k, v in dados.items() if v}
    params["next"] = f"/nfe/recebidas?vincular={nfe_dist.id}"
    return "/fornecedores/novo?" + urlencode(params)


@router.post("/recebidas/{nfe_id}/vincular-fornecedor")
def vincular_fornecedor_nfe_recebida(request: Request, nfe_id: int, db: Session = Depends(get_db)):
    from models import NFeDistribuida
    n = db.query(NFeDistribuida).filter(NFeDistribuida.id == nfe_id).first()
    if not n:
        request.session["error"] = "NFe recebida não encontrada"
        return RedirectResponse(url="/nfe/recebidas", status_code=303)
    fornecedor = _resolver_fornecedor_nfe_recebida(db, n)
    if not fornecedor:
        if _emitente_valido_nfe_recebida(db, n):
            request.session["message"] = {
                "tipo": "warning",
                "texto": f"Fornecedor '{n.emitente_nome or ''}' ainda não cadastrado. Preencha e salve o cadastro para vincular à NFe.",
            }
            return RedirectResponse(url=_url_cadastro_fornecedor_nfe(n), status_code=303)
        request.session["error"] = "Não foi possível vincular fornecedor (emitente sem CNPJ ou é a própria empresa)."
        return RedirectResponse(url="/nfe/recebidas", status_code=303)
    n.fornecedor_id = fornecedor.id
    db.commit()
    request.session["message"] = f"Fornecedor '{fornecedor.nome}' vinculado à NFe."
    return RedirectResponse(url="/nfe/recebidas", status_code=303)


@router.get("/recebidas/{nfe_id}/parcelas-info")
def parcelas_info_nfe_recebida(request: Request, nfe_id: int, db: Session = Depends(get_db)):
    """Retorna dados para o popup de geracao de conta a pagar da NFe recebida.

    Inclui as duplicatas lidas do XML (se houver) para que a UI gere N parcelas
    automaticamente, ou solicite preenchimento manual quando ausentes.
    """
    from models import NFeDistribuida, ContaPagar, StatusConta
    from services.nfe_distribuicao import extrair_duplicatas_nfe

    n = db.query(NFeDistribuida).filter(NFeDistribuida.id == nfe_id).first()
    if not n:
        return JSONResponse({"error": "NFe recebida não encontrada"}, status_code=404)

    fornecedor = _resolver_fornecedor_nfe_recebida(db, n)
    descricao = f"NFe {n.numero} - {n.emitente_nome or ''}".strip()
    ja_existe = False
    if fornecedor:
        ja_existe = db.query(ContaPagar).filter(
            ContaPagar.descricao.like(descricao + "%"),
            ContaPagar.fornecedor_id == fornecedor.id,
            ContaPagar.status.in_([StatusConta.PENDENTE, StatusConta.VENCIDO]),
        ).first() is not None

    try:
        emissao = datetime.strptime(n.dh_emi[:10], '%Y-%m-%d').date() if n.dh_emi else date.today()
    except Exception:
        emissao = date.today()

    duplicatas = extrair_duplicatas_nfe(n.xml) if n.xml else []
    dup_json = [
        {
            "numero": d["numero"],
            "vencimento": d["vencimento"].isoformat() if d["vencimento"] else "",
            "valor": float(d["valor"]),
        }
        for d in duplicatas
    ]

    return JSONResponse({
        "nfe_id": n.id,
        "numero": n.numero,
        "emitente": n.emitente_nome or "",
        "valor_total": float(n.valor or 0),
        "emissao": emissao.isoformat(),
        "fornecedor_cadastrado": fornecedor is not None,
        "fornecedor_vinculado": fornecedor is not None,
        "fornecedor_nome": fornecedor.nome if fornecedor else "",
        "cadastro_url": None if fornecedor else (
            _url_cadastro_fornecedor_nfe(n) if _emitente_valido_nfe_recebida(db, n) else None
        ),
        "emitente_invalido": fornecedor is None and not _emitente_valido_nfe_recebida(db, n),
        "ja_existe_conta": ja_existe,
        "tem_duplicatas": len(dup_json) > 0,
        "duplicatas": dup_json,
    })


@router.post("/recebidas/{nfe_id}/gerar-conta")
def gerar_conta_nfe_recebida(
    request: Request,
    nfe_id: int,
    db: Session = Depends(get_db),
    parcela_numero: list[str] = Form(default=None),
    parcela_vencimento: list[str] = Form(default=None),
    parcela_valor: list[str] = Form(default=None),
    confirmar: str = Form(default=None),
):
    from models import NFeDistribuida, ContaPagar, StatusConta
    from services.nfe_distribuicao import extrair_duplicatas_nfe
    from services.parcelamento import gerar_contas_pagar_parcelas

    n = db.query(NFeDistribuida).filter(NFeDistribuida.id == nfe_id).first()
    if not n:
        request.session["error"] = "NFe recebida não encontrada"
        return RedirectResponse(url="/nfe/recebidas", status_code=303)
    fornecedor = _resolver_fornecedor_nfe_recebida(db, n)
    if not fornecedor:
        if _emitente_valido_nfe_recebida(db, n):
            request.session["message"] = {
                "tipo": "warning",
                "texto": f"Fornecedor '{n.emitente_nome or ''}' ainda não cadastrado. Cadastre-o para gerar a conta a pagar.",
            }
            return RedirectResponse(url=_url_cadastro_fornecedor_nfe(n), status_code=303)
        request.session["error"] = "Não foi possível identificar o fornecedor (emitente sem CNPJ ou é a própria empresa)."
        return RedirectResponse(url="/nfe/recebidas", status_code=303)
    n.fornecedor_id = fornecedor.id
    descricao = f"NFe {n.numero} - {n.emitente_nome or ''}".strip()
    existente = db.query(ContaPagar).filter(
        ContaPagar.descricao.like(descricao + "%"),
        ContaPagar.fornecedor_id == fornecedor.id,
        ContaPagar.status.in_([StatusConta.PENDENTE, StatusConta.VENCIDO]),
    ).first()
    if existente and not confirmar:
        request.session["error"] = "Já existe conta a pagar para esta NFe."
        db.commit()
        return RedirectResponse(url="/nfe/recebidas", status_code=303)

    try:
        emissao = datetime.strptime(n.dh_emi[:10], '%Y-%m-%d').date() if n.dh_emi else date.today()
    except Exception:
        emissao = date.today()

    # 1) Parcelas informadas pelo popup (lidas do XML ou digitadas manualmente)
    parcelas = []
    if parcela_valor:
        for i, valor_raw in enumerate(parcela_valor):
            valor_raw = (valor_raw or "").strip().replace(",", ".")
            if not valor_raw:
                continue
            try:
                valor = Decimal(valor_raw)
            except Exception:
                request.session["error"] = "Valor de parcela inválido."
                return RedirectResponse(url="/nfe/recebidas", status_code=303)
            venc_raw = (parcela_vencimento[i] if parcela_vencimento and i < len(parcela_vencimento) else "").strip()
            try:
                venc = datetime.strptime(venc_raw[:10], '%Y-%m-%d').date() if venc_raw else emissao
            except Exception:
                venc = emissao
            num_raw = (parcela_numero[i] if parcela_numero and i < len(parcela_numero) else "").strip()
            parcelas.append({"numero": num_raw or (i + 1), "valor": valor, "vencimento": venc})

    # 2) Sem parcelas no formulario: tenta ler duplicatas direto do XML (fallback)
    if not parcelas and n.xml:
        for d in extrair_duplicatas_nfe(n.xml):
            parcelas.append({
                "numero": d["numero"],
                "valor": d["valor"],
                "vencimento": d["vencimento"] or emissao,
            })

    # 3) Ainda sem parcelas: conta unica com o valor total da NFe
    if not parcelas:
        parcelas = [{"numero": 1, "valor": Decimal(str(n.valor or 0)), "vencimento": emissao}]

    contas = gerar_contas_pagar_parcelas(
        db,
        fornecedor_id=fornecedor.id,
        descricao=descricao,
        parcelas=parcelas,
        numero_documento=n.numero,
    )
    db.commit()

    if len(contas) > 1:
        request.session["message"] = f"{len(contas)} parcelas (contas a pagar) criadas com sucesso!"
    else:
        request.session["message"] = "Conta a pagar criada com sucesso!"
    return RedirectResponse(url="/nfe/recebidas", status_code=303)


@router.get("/config")
def config_nfe(request: Request, db: Session = Depends(get_db)):
    empresa = db.query(Empresa).first()
    cfop_list = db.query(CfopNatureza).order_by(CfopNatureza.cfop).all()
    return request.app.state.templates.TemplateResponse(request, 
        "nfe/config.html",
        {"request": request, "empresa": empresa,
         "cfop_list": cfop_list,
         "messages": _get_messages(request)}
    )


@router.post("/config")
def salvar_config(
    request: Request, db: Session = Depends(get_db),
    notaas_api_key: str = Form(None),
    notaas_ambiente: str = Form("2"),
    serie_nfe: int = Form(1),
    ultimo_numero_nfe: int = Form(0),
    cfop_padrao: str = Form("5102"),
):
    empresa = db.query(Empresa).first()
    if not empresa:
        request.session["error"] = "Empresa não configurada"
        return RedirectResponse(url="/nfe/config", status_code=303)
    if notaas_api_key:
        empresa.notaas_api_key = notaas_api_key
    empresa.notaas_ambiente = notaas_ambiente
    empresa.serie_nfe = serie_nfe
    empresa.ultimo_numero_nfe = ultimo_numero_nfe
    empresa.cfop_padrao = cfop_padrao
    db.commit()
    request.session["message"] = "Configurações NFe salvas!"
    return RedirectResponse(url="/nfe/config", status_code=303)


@router.get("/emitir/pedido/{pedido_id}")
def emitir_pedido_form(
    request: Request, pedido_id: int, db: Session = Depends(get_db),
):
    empresa = db.query(Empresa).first()
    pedido = db.query(PedidoVenda).options(
        joinedload(PedidoVenda.cliente),
        joinedload(PedidoVenda.itens).joinedload(PedidoVendaItem.produto)
    ).filter(PedidoVenda.id == pedido_id).first()
    if not pedido:
        request.session["error"] = "Pedido não encontrado"
        return RedirectResponse(url="/nfe", status_code=303)

    itens_nfe, itens_nfse = explodir_itens(pedido=pedido, db=db)
    return request.app.state.templates.TemplateResponse(request, 
        "nfe/emissao.html",
        {"request": request, "pedido": pedido, "itens_nfe": itens_nfe,
         "itens_nfse": itens_nfse, "empresa": empresa,
         "messages": _get_messages(request)}
    )


@router.post("/emitir/pedido/{pedido_id}")
def emitir_pedido_submit(
    request: Request, pedido_id: int, db: Session = Depends(get_db),
    natureza_operacao: str = Form("Venda de mercadoria"),
    cfop: str = Form(None),
    suprimir_ibpt: Optional[bool] = Form(None),
):
    empresa = db.query(Empresa).first()
    if not empresa or not empresa.notaas_api_key:
        request.session["error"] = "API Key NotaAs não configurada"
        return RedirectResponse(url="/nfe/config", status_code=303)

    pedido = db.query(PedidoVenda).options(
        joinedload(PedidoVenda.cliente),
        joinedload(PedidoVenda.itens).joinedload(PedidoVendaItem.produto)
    ).filter(PedidoVenda.id == pedido_id).first()
    if not pedido:
        request.session["error"] = "Pedido não encontrado"
        return RedirectResponse(url="/nfe", status_code=303)

    # Regra unica de faturamento (services/guarda_faturamento.py) — mesma que
    # protege `finalizar_pedido`, `POST /nfse/...` e a consolidacao.
    bloqueio = bloqueio_faturamento(pedido)
    if bloqueio:
        request.session["error"] = bloqueio["completa"]
        return RedirectResponse(url=f"/pedidos/{pedido_id}", status_code=303)

    nfe_existente = db.query(NFe).filter(NFe.pedido_id == pedido_id).first()
    if nfe_existente:
        request.session["error"] = "Este pedido já possui uma NFe emitida. Cancele a nota existente para emitir uma nova."
        return RedirectResponse(url=f"/pedidos/{pedido_id}", status_code=303)

    itens_nfe, itens_nfse = explodir_itens(pedido=pedido, db=db)
    if not itens_nfe:
        if itens_nfse:
            request.session["message"] = "Pedido contém apenas serviços. Redirecionando para emissão de NFSe."
            return RedirectResponse(url=f"/nfse/emitir/{pedido_id}", status_code=303)
        else:
            request.session["error"] = "Nenhum item do tipo produto para emitir NFe"
        return RedirectResponse(url=f"/nfe/emitir/pedido/{pedido_id}", status_code=303)

    cliente = pedido.cliente
    ie = _limpar_doc(cliente.inscricao_estadual) if hasattr(cliente, 'inscricao_estadual') else None
    if not ie and not cliente.isento_ie and cliente.indicador_ie != "nao_contribuinte":
        request.session["error"] = f"Cliente '{cliente.nome}' não possui Inscrição Estadual e não está marcado como Isento IE ou Não contribuinte. Cadastre a IE, marque como isento, ou altere o Tipo Contribuinte para Não contribuinte."
        return RedirectResponse(url=f"/nfe/emitir/pedido/{pedido_id}", status_code=303)

    try:
        numero_nfe = _proximo_numero(empresa, db)
        # Desconto do pedido: rateado entre a NFe (produtos, como vDesc) e a
        # NFSe (servicos, no valor unitario) proporcionalmente ao bruto de cada
        # lado. NFeItem guarda vDesc; o total da nota sai LIQUIDO.
        from services.desconto import (
            distribuir_desconto, total_bruto as _total_bruto, ratear_por_bruto,
            calcular_valores_com_desconto,
        )
        bruto_nfe = _total_bruto(itens_nfe)
        bruto_nfse = _total_bruto(itens_nfse)
        desc_nfe, desc_nfse = ratear_por_bruto(bruto_nfe, bruto_nfse, pedido.valor_desconto or 0)
        distribuir_desconto(itens_nfe, desc_nfe)
        valores_nfse = calcular_valores_com_desconto(itens_nfse, desc_nfse)
        total = bruto_nfe - desc_nfe
        now = _agora_local(empresa)
        suprimir_ibpt = _resolver_suprimir_ibpt(suprimir_ibpt, cfop, empresa)
        nfe = NFe(
            pedido_id=pedido_id,
            origem="pedido",
            cliente_id=cliente.id,
            numero=numero_nfe,
            serie=empresa.serie_nfe or 1,
            status="rascunho",
            natureza_operacao=natureza_operacao,
            cfop=cfop or empresa.cfop_padrao,
            valor_total=total,
            data_emissao=now,
            data_saida=now,
            forma_pagamento=forma_pagamento_str(pedido.forma_pagamento),
            suprimir_ibpt=suprimir_ibpt,
            aliquota_federal=empresa.nfe_aliquota_federal or 0.0,
            aliquota_estadual=empresa.nfe_aliquota_estadual or 0.0,
        )
        db.add(nfe)
        db.flush()

        for item in itens_nfe:
            nfe_item = NFeItem(
                nfe_id=nfe.id,
                produto_id=item.get("produto_id"),
                variacao_id=item.get("variacao_id"),
                descricao=item.get("descricao", ""),
                ncm=item.get("ncm"),
                cfop=cfop or empresa.cfop_padrao,
                unidade=item.get("unidade", "UN"),
                quantidade=item.get("quantidade", 1),
                preco_unitario=item.get("preco_unitario", 0),
                total=Decimal(str(item.get("quantidade", 1) or 1)) * Decimal(str(item.get("preco_unitario", 0) or 0)),
                desconto=item.get("desconto") or 0,
                cst=item.get("cst"),
                csosn=item.get("csosn"),
                aliquota_icms=item.get("aliquota_icms"),
                aliquota_pis=item.get("aliquota_pis"),
                aliquota_cofins=item.get("aliquota_cofins"),
                cest=item.get("cest"),
                codigo_beneficio_fiscal=item.get("codigo_beneficio_fiscal"),
            )
            db.add(nfe_item)

        # Criar NFSe somente se houver itens de serviço no pedido
        numero_nfse = None
        if itens_nfse:
            codigos_lc116 = set()
            for item in itens_nfse:
                if item.produto and item.produto.codigo_lc116:
                    codigos_lc116.add(item.produto.codigo_lc116)
            if len(codigos_lc116) > 1:
                db.rollback()
                request.session["error"] = f"Pedido possui itens de serviço com códigos LC116 diferentes: {', '.join(sorted(codigos_lc116))}. A prefeitura de Dourados-MS não aceita múltiplos códigos na mesma NFS-e. Remova ou separe os itens em pedidos diferentes."
                return RedirectResponse(url=f"/nfe/emitir/pedido/{pedido_id}", status_code=303)

            numero_nfse = str((empresa.ultimo_numero_nfse or 0) + 1)
            empresa.ultimo_numero_nfse = int(numero_nfse)
            # Servicos: sem campo de desconto por item, o rateio entra no valor
            # unitario — o total da NFS-e sai liquido igual ao do pedido.
            valor_servicos = sum((t for _, t in valores_nfse), Decimal("0"))

            iss_retido = getattr(cliente, 'iss_retido', False) or False
            nfse = NFSe(
                pedido_id=pedido_id,
                numero=numero_nfse,
                status="rascunho",
                valor_total=valor_servicos,
                data_emissao=now,
                forma_pagamento=pedido.forma_pagamento or "NFSe",
                iss_retido=iss_retido,
                aliquota_iss=empresa.aliquota_iss or 2.0,
                aliquota_federal=empresa.aliquota_federal or 0.0,
                aliquota_estadual=empresa.aliquota_estadual or 0.0,
                aliquota_municipal=empresa.aliquota_municipal or 0.0,
            )
            db.add(nfse)
            db.flush()

            for idx, item in enumerate(itens_nfse):
                _unit, _tot = valores_nfse[idx]
                nfse_item = NFSeItem(
                    nfse_id=nfse.id,
                    produto_id=item.produto_id,
                    variacao_id=item.variacao_id,
                    descricao=item.descricao or item.produto.nome,
                    quantidade=Decimal(str(item.quantidade or 1)),
                    valor_unitario=_unit,
                    valor_total=_tot,
                    codigo_servico=item.produto.codigo_lc116 or "",
                    tributacao_municipal=item.produto.codigo_tributacao_municipal or "",
                )
                db.add(nfse_item)

        # NENHUMA conta a receber e criada aqui: enquanto a nota e apenas
        # RASCUNHO, nao existe documento fiscal autorizado. A cobranca (e o
        # boleto) sao gerados na TRANSMISSAO, por _garantir_cobranca_nfe
        # (NFe) e _garantir_cobranca_nfse (NFSe), que respeitam a flag
        # "Gerar Cobranca", o parcelamento do pedido e gravam pedido_id.
        # Excecao (sem nota): "Gerar recibo (sem NFs)" em finalizar_pedido.
        db.commit()
        msg = f"Rascunho NFe #{numero_nfe} salvo! Revise antes de transmitir."
        if numero_nfse:
            msg += f" Rascunho NFSe #{numero_nfse} criado para os serviços."
        request.session["message"] = msg
        return RedirectResponse(url=f"/nfe/{nfe.id}/previa", status_code=303)
    except Exception as e:
        db.rollback()
        request.session["error"] = f"Erro ao salvar rascunho NFe: {str(e)}"
        return RedirectResponse(url=f"/nfe/emitir/pedido/{pedido_id}", status_code=303)


@router.get("/emitir/os/{os_id}")
def emitir_os_form(
    request: Request, os_id: int, db: Session = Depends(get_db),
):
    empresa = db.query(Empresa).first()
    os = db.query(OrdemServico).options(
        joinedload(OrdemServico.cliente)
    ).filter(OrdemServico.id == os_id).first()
    if not os:
        request.session["error"] = "Ordem de Serviço não encontrada"
        return RedirectResponse(url="/ordens-servico", status_code=303)

    if not os.valor_pecas or os.valor_pecas <= 0:
        request.session["message"] = "OS sem valor de peças. Redirecionando para emissão de NFSe."
        return RedirectResponse(url=f"/nfse/emitir/os/{os_id}", status_code=303)

    itens_nfe, _ = explodir_itens(os=os, db=db)
    return request.app.state.templates.TemplateResponse(request, 
        "nfe/emissao.html",
        {"request": request, "pedido": os, "itens_nfe": itens_nfe,
         "itens_nfse": [], "empresa": empresa, "origem_os": True,
         "total_os": os.valor_total,
         "messages": _get_messages(request)}
    )


@router.post("/emitir/os/{os_id}")
def emitir_os_submit(
    request: Request, os_id: int, db: Session = Depends(get_db),
    natureza_operacao: str = Form("Venda de mercadoria"),
    cfop: str = Form(None),
    incluir_observacao: str = Form(""),
    suprimir_ibpt: Optional[bool] = Form(None),
    nfe_referenciada: str = Form(""),
):
    empresa = db.query(Empresa).first()
    if not empresa or not empresa.notaas_api_key:
        request.session["error"] = "API Key NotaAs não configurada"
        return RedirectResponse(url="/nfe/config", status_code=303)

    os = db.query(OrdemServico).options(
        joinedload(OrdemServico.cliente)
    ).filter(OrdemServico.id == os_id).first()
    if not os:
        request.session["error"] = "Ordem de Serviço não encontrada"
        return RedirectResponse(url="/ordens-servico", status_code=303)

    if not os.valor_pecas or os.valor_pecas <= 0:
        request.session["error"] = "OS sem valor de peças para emitir NFe"
        return RedirectResponse(url=f"/nfe/emitir/os/{os_id}", status_code=303)

    itens_nfe, _ = explodir_itens(os=os, db=db)
    if not itens_nfe:
        request.session["error"] = "Nenhum item de produto para emitir NFe"
        return RedirectResponse(url=f"/nfe/emitir/os/{os_id}", status_code=303)

    cliente = os.cliente
    ie = _limpar_doc(cliente.inscricao_estadual) if hasattr(cliente, 'inscricao_estadual') else None
    if not ie and not cliente.isento_ie and cliente.indicador_ie != "nao_contribuinte":
        request.session["error"] = f"Cliente '{cliente.nome}' não possui Inscrição Estadual e não está marcado como Isento IE ou Não contribuinte."
        return RedirectResponse(url=f"/nfe/emitir/os/{os_id}", status_code=303)

    chave_ref, erro_ref = _resolver_nfe_referenciada(nfe_referenciada)
    if erro_ref:
        request.session["error"] = erro_ref
        return RedirectResponse(url=f"/nfe/emitir/os/{os_id}", status_code=303)

    try:
        numero_nfe = _proximo_numero(empresa, db)
        total = sum(Decimal(str(i.get("preco_unitario", 0) or 0)) * Decimal(str(i.get("quantidade", 0) or 0)) for i in itens_nfe)
        now = _agora_local(empresa)
        suprimir_ibpt = _resolver_suprimir_ibpt(suprimir_ibpt, cfop, empresa)
        nfe = NFe(
            os_id=os_id,
            origem="os",
            cliente_id=cliente.id,
            numero=numero_nfe,
            serie=empresa.serie_nfe or 1,
            status="rascunho",
            natureza_operacao=natureza_operacao,
            cfop=cfop or empresa.cfop_padrao,
            valor_total=total,
            data_emissao=now,
            data_saida=now,
            aliquota_federal=empresa.nfe_aliquota_federal or 0.0,
            aliquota_estadual=empresa.nfe_aliquota_estadual or 0.0,
            # Vai para <infCpl> (dados complementares). O limite do layout NFe e
            # 5000 caracteres e a montar_payload_nfe ainda concatena o texto de
            # tributos IBPT, entao a observacao vem capped para caber com ele.
            observacoes=(
                (os.observacao or "").strip()[:_LIMITE_OBSERVACAO_NFE] if incluir_observacao else None
            ) or None,
            suprimir_ibpt=suprimir_ibpt,
            nfe_referenciada=chave_ref,
        )
        db.add(nfe)
        db.flush()

        for item in itens_nfe:
            nfe_item = NFeItem(
                nfe_id=nfe.id,
                produto_id=item.get("produto_id"),
                variacao_id=item.get("variacao_id"),
                descricao=item.get("descricao", ""),
                ncm=item.get("ncm"),
                cfop=cfop or empresa.cfop_padrao,
                unidade=item.get("unidade", "UN"),
                quantidade=item.get("quantidade", 1),
                preco_unitario=item.get("preco_unitario", 0),
                total=Decimal(str(item.get("quantidade", 1) or 1)) * Decimal(str(item.get("preco_unitario", 0) or 0)),
                desconto=item.get("desconto") or 0,
                cst=item.get("cst"),
                csosn=item.get("csosn"),
                aliquota_icms=item.get("aliquota_icms"),
                aliquota_pis=item.get("aliquota_pis"),
                aliquota_cofins=item.get("aliquota_cofins"),
                cest=item.get("cest"),
                codigo_beneficio_fiscal=item.get("codigo_beneficio_fiscal"),
            )
            db.add(nfe_item)

        db.commit()
        request.session["message"] = f"Rascunho NFe #{numero_nfe} salvo para OS #{os_id}! Revise antes de transmitir."
        return RedirectResponse(url=f"/nfe/{nfe.id}/previa", status_code=303)
    except Exception as e:
        db.rollback()
        request.session["error"] = f"Erro ao salvar rascunho NFe: {str(e)}"
        return RedirectResponse(url=f"/nfe/emitir/os/{os_id}", status_code=303)


@router.get("/emitir/consolidacao/{consolidacao_id}")
def emitir_consolidacao_form(
    request: Request, consolidacao_id: int, db: Session = Depends(get_db),
):
    empresa = db.query(Empresa).first()
    consolidacao = db.query(PedidoConsolidado).options(
        joinedload(PedidoConsolidado.cliente),
        joinedload(PedidoConsolidado.itens).joinedload(PedidoConsolidadoItem.produto)
    ).filter(PedidoConsolidado.id == consolidacao_id).first()
    if not consolidacao:
        request.session["error"] = "Consolidação não encontrada"
        return RedirectResponse(url="/consolidacoes", status_code=303)

    if consolidacao.status != "concluido":
        request.session["error"] = "Apenas consolidações finalizadas podem emitir NFe"
        return RedirectResponse(url=f"/consolidacoes/{consolidacao_id}", status_code=303)

    itens_nfe, itens_nfse = explodir_itens_consolidacao(consolidacao=consolidacao, db=db)
    return request.app.state.templates.TemplateResponse(request, 
        "nfe/emissao.html",
        {"request": request, "pedido": consolidacao, "itens_nfe": itens_nfe,
         "itens_nfse": itens_nfse, "empresa": empresa,
         "messages": _get_messages(request)}
    )


@router.post("/emitir/consolidacao/{consolidacao_id}")
def emitir_consolidacao_submit(
    request: Request, consolidacao_id: int, db: Session = Depends(get_db),
    natureza_operacao: str = Form("Venda de mercadoria"),
    cfop: str = Form(None),
    observacoes: str = Form(""),
    suprimir_ibpt: Optional[bool] = Form(None),
    primeiro_vencimento: str = Form(""),
    num_parcelas: int = Form(1),
    intervalo_dias: int = Form(30),
):
    empresa = db.query(Empresa).first()
    if not empresa or not empresa.notaas_api_key:
        request.session["error"] = "API Key NotaAs não configurada"
        return RedirectResponse(url="/nfe/config", status_code=303)

    consolidacao = db.query(PedidoConsolidado).options(
        joinedload(PedidoConsolidado.cliente),
        joinedload(PedidoConsolidado.itens).joinedload(PedidoConsolidadoItem.produto)
    ).filter(PedidoConsolidado.id == consolidacao_id).first()
    if not consolidacao:
        request.session["error"] = "Consolidação não encontrada"
        return RedirectResponse(url="/consolidacoes", status_code=303)

    if consolidacao.status != "concluido":
        request.session["error"] = "Apenas consolidações finalizadas podem emitir NFe"
        return RedirectResponse(url=f"/consolidacoes/{consolidacao_id}", status_code=303)

    itens_nfe, itens_nfse = explodir_itens_consolidacao(consolidacao=consolidacao, db=db)

    # Vencimento/parcelamento informados na tela de emissão passam a valer para
    # os rascunhos (<cobr>/<dup>) e para a cobrança agrupada da consolidação.
    from services.parcelamento import aplicar_condicao_pagamento
    aplicar_condicao_pagamento(
        consolidacao,
        primeiro_vencimento=primeiro_vencimento,
        num_parcelas=num_parcelas,
        intervalo_dias=intervalo_dias,
    )

    if not itens_nfe:
        if itens_nfse:
            request.session["message"] = "Consolidação contém apenas serviços. Redirecionando para emissão de NFSe."
            return RedirectResponse(url=f"/nfse/emitir/consolidacao/{consolidacao_id}", status_code=303)
        else:
            request.session["error"] = "Nenhum item do tipo produto para emitir NFe"
        return RedirectResponse(url=f"/nfe/emitir/consolidacao/{consolidacao_id}", status_code=303)

    # Evita duplicar rascunhos: se já houver NFe/NFSe para a consolidação, avisa
    # em vez de recriar. A emissão em /nfse/emitir/consolidacao já oferece as
    # opções granulares "manter" / "regenerar" (por documento).
    nfe_existente = db.query(NFe).filter(NFe.consolidacao_id == consolidacao_id).order_by(NFe.id.desc()).first()
    nfse_existente = consolidacao.nfse
    _RASCUNHO = {"rascunho", "erro"}

    def _e_rascunho(x):
        return bool(x and (x.status or "").lower() in _RASCUNHO)

    if _e_rascunho(nfe_existente) or _e_rascunho(nfse_existente):
        request.session["error"] = (
            "Já existe rascunho de NFe/NFSe nesta consolidação. Exclua o rascunho "
            "anterior ou use a emissão de NFSe (manter/regenerar) para evitar duplicidade."
        )
        return RedirectResponse(url=f"/nfe/emitir/consolidacao/{consolidacao_id}", status_code=303)
    if (nfe_existente and not _e_rascunho(nfe_existente)) or (nfse_existente and not _e_rascunho(nfse_existente)):
        request.session["error"] = "NFe/NFSe da consolidação já foram transmitidas; não é possível recriar o rascunho."
        return RedirectResponse(url=f"/nfe/emitir/consolidacao/{consolidacao_id}", status_code=303)

    cliente = consolidacao.cliente
    ie = _limpar_doc(cliente.inscricao_estadual) if hasattr(cliente, 'inscricao_estadual') else None
    if not ie and not cliente.isento_ie and cliente.indicador_ie != "nao_contribuinte":
        request.session["error"] = f"Cliente '{cliente.nome}' não possui Inscrição Estadual e não está marcado como Isento IE ou Não contribuinte. Cadastre a IE, marque como isento, ou altere o Tipo Contribuinte para Não contribuinte."
        return RedirectResponse(url=f"/nfe/emitir/consolidacao/{consolidacao_id}", status_code=303)

    try:
        numero_nfe = _proximo_numero(empresa, db)
        # Desconto da consolidacao (soma dos pedidos de origem), rateado entre
        # NFe (vDesc por item) e NFSe (valor unitario) proporcionalmente.
        from services.desconto import (
            distribuir_desconto, total_bruto as _total_bruto, ratear_por_bruto,
            calcular_valores_com_desconto,
        )
        bruto_nfe = _total_bruto(itens_nfe)
        bruto_nfse = _total_bruto(itens_nfse)
        desc_nfe, desc_nfse = ratear_por_bruto(bruto_nfe, bruto_nfse, consolidacao.valor_desconto or 0)
        distribuir_desconto(itens_nfe, desc_nfe)
        valores_nfse = calcular_valores_com_desconto(itens_nfse, desc_nfse)
        total = bruto_nfe - desc_nfe
        now = _agora_local(empresa)
        suprimir_ibpt = _resolver_suprimir_ibpt(suprimir_ibpt, cfop, empresa)
        nfe = NFe(
            consolidacao_id=consolidacao_id,
            origem="consolidacao",
            cliente_id=cliente.id,
            numero=numero_nfe,
            serie=empresa.serie_nfe or 1,
            status="rascunho",
            natureza_operacao=natureza_operacao,
            cfop=cfop or empresa.cfop_padrao,
            valor_total=total,
            data_emissao=now,
            data_saida=now,
            forma_pagamento=consolidacao.forma_pagamento or None,
            # Vai para <infCpl> (dados complementares). Mesmo corte da OS: o
            # layout aceita 5000 e ainda entra o texto de tributos IBPT.
            observacoes=(
                (observacoes or "").strip()[:_LIMITE_OBSERVACAO_NFE]
            ) or None,
            aliquota_federal=empresa.nfe_aliquota_federal or 0.0,
            aliquota_estadual=empresa.nfe_aliquota_estadual or 0.0,
            suprimir_ibpt=suprimir_ibpt,
        )
        db.add(nfe)
        db.flush()

        for item in itens_nfe:
            nfe_item = NFeItem(
                nfe_id=nfe.id,
                produto_id=item.get("produto_id"),
                variacao_id=item.get("variacao_id"),
                descricao=item.get("descricao", ""),
                ncm=item.get("ncm"),
                cfop=cfop or empresa.cfop_padrao,
                unidade=item.get("unidade", "UN"),
                quantidade=item.get("quantidade", 1),
                preco_unitario=item.get("preco_unitario", 0),
                total=Decimal(str(item.get("quantidade", 1) or 1)) * Decimal(str(item.get("preco_unitario", 0) or 0)),
                desconto=item.get("desconto") or 0,
                cst=item.get("cst"),
                csosn=item.get("csosn"),
                aliquota_icms=item.get("aliquota_icms"),
                aliquota_pis=item.get("aliquota_pis"),
                aliquota_cofins=item.get("aliquota_cofins"),
                cest=item.get("cest"),
                codigo_beneficio_fiscal=item.get("codigo_beneficio_fiscal"),
            )
            db.add(nfe_item)

        # Criar NFSe somente se houver itens de serviço. Sem esse guard, uma
        # consolidação com apenas produtos gerava uma NFSe com valor zerado.
        if not itens_nfse:
            nfse = None
        else:
            codigos_lc116 = set()
            for item in itens_nfse:
                if item.produto and item.produto.codigo_lc116:
                    codigos_lc116.add(item.produto.codigo_lc116)
            if len(codigos_lc116) > 1:
                db.rollback()
                request.session["error"] = f"Consolidação possui itens de serviço com códigos LC116 diferentes: {', '.join(sorted(codigos_lc116))}. A prefeitura de Dourados-MS não aceita múltiplos códigos na mesma NFS-e. Remova ou separe os itens em consolidações diferentes."
                return RedirectResponse(url=f"/nfe/emitir/consolidacao/{consolidacao_id}", status_code=303)

            numero_nfse = str((empresa.ultimo_numero_nfse or 0) + 1)
            empresa.ultimo_numero_nfse = int(numero_nfse)
            # `item.total` já é a soma (quantidade * preco_unitario) agregada na
            # consolidação: não multiplicar por `item.quantidade` de novo.
            # O desconto entra no valor unitario (NFS-e não tem vDesc por item).
            valor_servicos = sum((t for _, t in valores_nfse), Decimal("0"))

            iss_retido = getattr(cliente, 'iss_retido', False) or False
            nfse = NFSe(
                consolidacao_id=consolidacao_id,
                cliente_id=cliente.id,
                numero=numero_nfse,
                status="rascunho",
                valor_total=valor_servicos,
                origem="consolidacao",
                data_emissao=now,
                forma_pagamento=consolidacao.forma_pagamento or "NFSe",
                iss_retido=iss_retido,
                aliquota_iss=empresa.aliquota_iss or 2.0,
                aliquota_federal=empresa.aliquota_federal or 0.0,
                aliquota_estadual=empresa.aliquota_estadual or 0.0,
                aliquota_municipal=empresa.aliquota_municipal or 0.0,
            )
            db.add(nfse)
            db.flush()

            for idx, item in enumerate(itens_nfse):
                _unit, _tot = valores_nfse[idx]
                nfse_item = NFSeItem(
                    nfse_id=nfse.id,
                    produto_id=item.produto_id,
                    variacao_id=item.variacao_id,
                    descricao=item.descricao or item.produto.nome,
                    quantidade=Decimal(str(item.quantidade or 1)),
                    valor_unitario=_unit,
                    valor_total=_tot,
                    codigo_servico=item.produto.codigo_lc116 or "",
                    tributacao_municipal=item.produto.codigo_tributacao_municipal or "",
                )
                db.add(nfse_item)

        db.commit()
        msg = f"Rascunho NFe #{numero_nfe} salvo! Revise antes de transmitir."
        if numero_nfse is not None:
            msg += f" Rascunho NFSe #{numero_nfse} criado para os serviços."
        request.session["message"] = msg
        return RedirectResponse(url=f"/nfe/{nfe.id}/previa", status_code=303)
    except Exception as e:
        db.rollback()
        request.session["error"] = f"Erro ao salvar rascunho NFe: {str(e)}"
        return RedirectResponse(url=f"/nfe/emitir/consolidacao/{consolidacao_id}", status_code=303)


@router.get("/emitir/avulsa")
def emitir_avulsa_form(
    request: Request, db: Session = Depends(get_db),
    editar: int = Query(None),
):
    empresa = db.query(Empresa).first()
    clientes = db.query(Cliente).order_by(Cliente.nome).all()
    produtos = db.query(Produto).filter(
        Produto.tipo == "produto", Produto.situacao == "A"
    ).order_by(Produto.nome).all()
    clientes_json = [{"id": c.id, "nome": c.nome, "cpf_cnpj": c.cpf_cnpj,
                       "cidade": c.cidade, "estado": c.estado} for c in clientes]
    produtos_json = [{"id": p.id, "nome": p.nome, "preco": float(p.preco or 0),
                        "ncm": p.ncm, "unidade": p.unidade or "UN",
                        "estoque": p.estoque or 0, "codigo": p.codigo or "",
                        "cst": p.cst, "csosn": p.csosn,
                        "aliquota_icms": float(p.aliquota_icms or 0) if p.aliquota_icms is not None else None,
                        "aliquota_pis": float(p.aliquota_pis or 0) if p.aliquota_pis is not None else None,
                        "aliquota_cofins": float(p.aliquota_cofins or 0) if p.aliquota_cofins is not None else None,
                        "cest": p.cest, "codigo_beneficio_fiscal": p.codigo_beneficio_fiscal,
                        "variacoes": [{"id": v.id, "nome_variacao": v.nome_variacao or "Padrão",
                                      "sku": v.sku or "", "estoque_atual": float(v.estoque_atual or 0)}
                                     for v in (p.variacoes or [])]} for p in produtos]

    saved_editar_id = request.session.pop("nfe_avulsa_editar_id", None)
    editar = saved_editar_id or editar
    saved_cliente_id = request.session.pop("nfe_avulsa_cliente_id", None)
    saved_cfop = request.session.pop("nfe_avulsa_cfop", None)
    saved_natureza = request.session.pop("nfe_avulsa_natureza", None)
    saved_itens = request.session.pop("nfe_avulsa_itens", None)
    saved_desconto = request.session.pop("nfe_avulsa_desconto", None)
    saved_data_emissao = request.session.pop("nfe_avulsa_data_emissao", None)
    saved_hora_emissao = request.session.pop("nfe_avulsa_hora_emissao", None)
    saved_data_saida = request.session.pop("nfe_avulsa_data_saida", None)
    saved_hora_saida = request.session.pop("nfe_avulsa_hora_saida", None)
    saved_finalidade = request.session.pop("nfe_avulsa_finalidade", None)
    saved_indicador_presenca = request.session.pop("nfe_avulsa_indicador_presenca", None)
    saved_observacoes = request.session.pop("nfe_avulsa_observacoes", None)
    saved_forma_pagamento = request.session.pop("nfe_avulsa_forma_pagamento", None)
    saved_modalidade_frete = request.session.pop("nfe_avulsa_modalidade_frete", None)
    saved_valor_frete = request.session.pop("nfe_avulsa_valor_frete", None)
    saved_transportadora_id = request.session.pop("nfe_avulsa_transportadora_id", None)
    saved_suprimir_ibpt = request.session.pop("nfe_avulsa_suprimir_ibpt", None)
    saved_nfe_referenciada = request.session.pop("nfe_avulsa_nfe_referenciada", None)
    erro_ie_cliente_id = request.session.pop("nfe_avulsa_erro_ie", None)

    # Sem valor salvo (emissao nova): o padrao vem do CFOP — remessa/retorno
    # nao e venda, entao o texto IBPT ja nasce suprimido.
    if saved_suprimir_ibpt is None:
        saved_suprimir_ibpt = cfop_nao_venda(saved_cfop or empresa.cfop_padrao or "5102")

    from models import Transportadora
    transportadoras = db.query(Transportadora).order_by(Transportadora.nome).all()

    return request.app.state.templates.TemplateResponse(request, 
        "nfe/emissao_avulsa.html",
        {"request": request, "empresa": empresa, "clientes": clientes,
         "produtos": produtos, "clientes_json": clientes_json,
         "produtos_json": produtos_json,
         "transportadoras": transportadoras,
         "messages": _get_messages(request),
         "editar": editar,
         "saved_cliente_id": saved_cliente_id,
         "saved_cfop": saved_cfop,
         "saved_natureza": saved_natureza,
         "saved_itens": saved_itens,
         "saved_desconto": saved_desconto,
         "saved_data_emissao": saved_data_emissao,
         "saved_hora_emissao": saved_hora_emissao,
         "saved_data_saida": saved_data_saida,
         "saved_hora_saida": saved_hora_saida,
         "saved_finalidade": saved_finalidade,
         "saved_indicador_presenca": saved_indicador_presenca,
         "saved_observacoes": saved_observacoes,
          "saved_forma_pagamento": saved_forma_pagamento,
          "saved_modalidade_frete": saved_modalidade_frete,
          "saved_valor_frete": saved_valor_frete,
          "saved_transportadora_id": saved_transportadora_id,
          "saved_suprimir_ibpt": saved_suprimir_ibpt,
          "saved_nfe_referenciada": saved_nfe_referenciada,
          "erro_ie_cliente_id": erro_ie_cliente_id}
    )


def _parse_nfe_datetime(data_str: str, hora_str: str) -> datetime:
    if data_str:
        try:
            h, m = hora_str.split(":") if hora_str else ("00", "00")
            return datetime.strptime(f"{data_str} {h}:{m}", "%Y-%m-%d %H:%M")
        except (ValueError, AttributeError):
            return datetime.now()
    return None


def _ajustar_data_saida(data_emissao, data_saida):
    """dhSaiEnt nao pode ser anterior a dhEmi (Rejeicao 506).

    Corrige o caso classico de saida no mesmo dia gravada como meia-noite:
    assume o horario da emissao.
    """
    if data_emissao and data_saida and data_saida < data_emissao:
        return data_emissao
    return data_saida


def _recalcular_total_nfe(nfe) -> Decimal:
    """Total da NFe = (bruto dos itens - desconto) + frete.

    O frete entra apenas no total da NFe e na sua cobranca; pedido,
    consolidacao e NFSe continuam sem frete.
    """
    total = sum(
        (Decimal(str(item.total or 0)) - Decimal(str(item.desconto or 0)))
        for item in nfe.itens
    )
    total += Decimal(str(nfe.valor_frete or 0))
    return total.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _sincronizar_cobranca_frete_nfe(db, nfe, delta) -> tuple:
    """Aplica o delta de frete nas parcelas da cobranca ja vinculada a NFe.

    Vale para o rascunho da NFe avulsa (que ja cria a cobranca antes de emitir)
    e para NFe de OS que ja tenha cobranca. Nao mexe em cobranca de pedido ou
    consolidacao sem vinculo direto com a nota. Nao faz commit.

    Retorna (ok, mensagem_erro).
    """
    delta = Decimal(str(delta or 0)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if delta == 0:
        return True, None
    contas = db.query(ContaReceber).filter(
        ContaReceber.nfe_id == nfe.id,
        ContaReceber.status.notin_([StatusConta.CANCELADO, StatusConta.EXCLUIDO]),
    ).order_by(ContaReceber.numero_parcela).all()
    if not contas:
        return True, None
    if any(c.boleto_emitido for c in contas):
        return False, (
            "A cobrança desta NFe já tem boleto emitido. Cancele o boleto "
            "antes de alterar o frete."
        )
    base = sum(Decimal(str(c.valor or 0)) for c in contas)
    if base <= 0:
        return False, "A cobrança vinculada está zerada; ajuste o frete manualmente."

    restante = delta
    for idx, conta in enumerate(contas):
        atual = Decimal(str(conta.valor or 0))
        if idx == len(contas) - 1:
            parte = restante
        else:
            parte = (delta * atual / base).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            restante -= parte
        novo = atual + parte
        if novo < 0:
            return False, "O novo frete deixaria uma parcela da cobrança negativa."
        conta.valor = novo
        # Contas a vista ja nascem PAGO; o valor_total guarda o recebido real.
        if conta.status == StatusConta.PAGO and conta.valor_total is not None:
            conta.valor_total = novo
    return True, None


@router.post("/emitir/avulsa")
def emitir_avulsa_submit(
    request: Request, db: Session = Depends(get_db),
    cliente_id: int = Form(...),
    natureza_operacao: str = Form("Venda de mercadoria"),
    cfop: str = Form(None),
    itens_json: str = Form(...),
    desconto: float = Form(0.0),
    data_emissao: str = Form(""),
    hora_emissao: str = Form(""),
    data_saida: str = Form(""),
    hora_saida: str = Form(""),
    finalidade: str = Form("normal"),
    indicador_presenca: int = Form(1),
    gerar_cobranca: bool = Form(False),
    forma_pagamento: str = Form(""),
    num_parcelas: int = Form(1),
    primeiro_vencimento: str = Form(""),
    intervalo_dias: int = Form(30),
    observacoes: str = Form(""),
    modalidade_frete: int = Form(9),
    valor_frete: float = Form(0.0),
    transportadora_id: Optional[str] = Form(None),
    suprimir_ibpt: Optional[bool] = Form(None),
    nfe_referenciada: str = Form(""),
):
    empresa = db.query(Empresa).first()
    if not empresa or not empresa.notaas_api_key:
        request.session["error"] = "API Key NotaAs não configurada"
        return RedirectResponse(url="/nfe/config", status_code=303)

    cliente = db.query(Cliente).filter(Cliente.id == cliente_id).first()
    if not cliente:
        request.session["error"] = "Cliente não encontrado"
        return RedirectResponse(url="/nfe/emitir/avulsa", status_code=303)

    try:
        itens_data = json.loads(itens_json)
    except json.JSONDecodeError:
        request.session["error"] = "JSON de itens inválido"
        return RedirectResponse(url="/nfe/emitir/avulsa", status_code=303)

    if not itens_data:
        request.session["error"] = "Adicione pelo menos um item"
        return RedirectResponse(url="/nfe/emitir/avulsa", status_code=303)

    from services.parcelamento import eh_sem_pagamento
    frete = Decimal(str(valor_frete or 0)).quantize(Decimal("0.01"))
    if frete < 0:
        request.session["error"] = "O valor do frete não pode ser negativo."
        return RedirectResponse(url="/nfe/emitir/avulsa", status_code=303)
    if frete > 0 and eh_sem_pagamento(forma_pagamento):
        request.session["error"] = (
            "Não é possível informar frete em operação sem pagamento (tPag 90). "
            "Altere a forma de pagamento antes."
        )
        return RedirectResponse(url="/nfe/emitir/avulsa", status_code=303)
    try:
        modalidade_frete = int(modalidade_frete if modalidade_frete is not None else 9)
    except (TypeError, ValueError):
        modalidade_frete = 9
    if modalidade_frete not in (0, 1, 2, 3, 4, 9):
        modalidade_frete = 9
    if frete > 0 and modalidade_frete == 9:
        modalidade_frete = 0

    chave_ref, erro_ref = _resolver_nfe_referenciada(nfe_referenciada)
    if erro_ref:
        request.session["error"] = erro_ref
        return RedirectResponse(url="/nfe/emitir/avulsa", status_code=303)
    if chave_ref and finalidade in ("devolucao", "credito"):
        request.session["error"] = (
            "Em nota de devolução/crédito a NF-e original deve ser referenciada por "
            "item (<DFeReferenciado>), não no cabeçalho. Deixe o campo de referência "
            "em branco ou use o fluxo próprio de devolução."
        )
        return RedirectResponse(url="/nfe/emitir/avulsa", status_code=303)

    ie = _limpar_doc(cliente.inscricao_estadual) if hasattr(cliente, 'inscricao_estadual') else None
    if not ie and not cliente.isento_ie and cliente.indicador_ie != "nao_contribuinte":
        request.session["nfe_avulsa_cliente_id"] = cliente_id
        request.session["nfe_avulsa_cfop"] = cfop
        request.session["nfe_avulsa_natureza"] = natureza_operacao
        request.session["nfe_avulsa_itens"] = itens_json
        request.session["nfe_avulsa_desconto"] = desconto
        request.session["nfe_avulsa_erro_ie"] = str(cliente.id)
        request.session["nfe_avulsa_data_emissao"] = data_emissao
        request.session["nfe_avulsa_hora_emissao"] = hora_emissao
        request.session["nfe_avulsa_data_saida"] = data_saida
        request.session["nfe_avulsa_hora_saida"] = hora_saida
        request.session["nfe_avulsa_finalidade"] = finalidade
        request.session["nfe_avulsa_indicador_presenca"] = indicador_presenca
        request.session["nfe_avulsa_observacoes"] = observacoes
        request.session["nfe_avulsa_modalidade_frete"] = modalidade_frete
        request.session["nfe_avulsa_valor_frete"] = float(frete)
        request.session["nfe_avulsa_transportadora_id"] = transportadora_id
        request.session["nfe_avulsa_suprimir_ibpt"] = _resolver_suprimir_ibpt(
            suprimir_ibpt, cfop, empresa
        )
        request.session["nfe_avulsa_nfe_referenciada"] = nfe_referenciada
        return RedirectResponse(url="/nfe/emitir/avulsa", status_code=303)

    itens_nfe = []
    for item in itens_data:
        prod_id = item.get("produto_id")
        origem = 0
        tributos = {}
        if prod_id:
            prod = db.query(Produto).filter(Produto.id == prod_id).first()
            if prod:
                origem = prod.origem or 0
                tributos = {
                    "cst": prod.cst,
                    "csosn": prod.csosn,
                    "aliquota_icms": prod.aliquota_icms,
                    "aliquota_pis": prod.aliquota_pis,
                    "aliquota_cofins": prod.aliquota_cofins,
                    "cest": prod.cest,
                    "codigo_beneficio_fiscal": prod.codigo_beneficio_fiscal,
                }
        itens_nfe.append({
            "produto_id": prod_id,
            "variacao_id": item.get("variacao_id"),
            "descricao": item.get("descricao", ""),
            "ncm": item.get("ncm") or "99999999",
            "unidade": item.get("unidade", "UN"),
            "quantidade": Decimal(str(item.get("quantidade", 1))),
            "preco_unitario": Decimal(str(item.get("preco_unitario", 0))),
            "origem": origem,
            "desconto": Decimal("0"),
            **tributos,
        })

    # Desconto global: vira vDesc de cada item (proporcional), mantendo o
    # preço unitário intacto. `valor_total` da NFe e o LIQUIDO (bruto - desconto),
    # senão a cobrança gerada depois sai pelo valor cheio.
    from services.desconto import distribuir_desconto, total_bruto as _total_bruto
    bruto = _total_bruto(itens_nfe)
    desconto_aplicado = distribuir_desconto(itens_nfe, desconto)

    try:
        numero_nfe = _proximo_numero(empresa, db)
        total = bruto - desconto_aplicado + frete
        suprimir_ibpt = _resolver_suprimir_ibpt(suprimir_ibpt, cfop, empresa)
        _dt_emissao = _parse_nfe_datetime(data_emissao, hora_emissao)
        nfe = NFe(
            cliente_id=cliente.id,
            numero=numero_nfe,
            serie=empresa.serie_nfe or 1,
            status="rascunho",
            natureza_operacao=natureza_operacao,
            cfop=cfop or empresa.cfop_padrao,
            valor_total=total,
            data_emissao=_dt_emissao,
            data_saida=_ajustar_data_saida(
                _dt_emissao, _parse_nfe_datetime(data_saida, hora_saida)
            ),
            finalidade=finalidade,
            indicador_presenca=indicador_presenca,
            forma_pagamento=forma_pagamento or None,
            modalidade_frete=modalidade_frete,
            valor_frete=frete,
            transportadora_id=int(transportadora_id) if transportadora_id else None,
            observacoes=observacoes or None,
            suprimir_ibpt=suprimir_ibpt,
            nfe_referenciada=chave_ref,
            aliquota_federal=empresa.nfe_aliquota_federal or 0.0,
            aliquota_estadual=empresa.nfe_aliquota_estadual or 0.0,
        )
        db.add(nfe)
        db.flush()

        for item in itens_nfe:
            nfe_item = NFeItem(
                nfe_id=nfe.id,
                produto_id=item.get("produto_id"),
                variacao_id=item.get("variacao_id"),
                descricao=item["descricao"],
                ncm=item["ncm"],
                cfop=cfop or empresa.cfop_padrao,
                unidade=item["unidade"],
                quantidade=item["quantidade"],
                preco_unitario=item["preco_unitario"],
                total=item["preco_unitario"] * item["quantidade"],
                desconto=item.get("desconto") or Decimal("0"),
                cst=item.get("cst"),
                csosn=item.get("csosn"),
                aliquota_icms=item.get("aliquota_icms"),
                aliquota_pis=item.get("aliquota_pis"),
                aliquota_cofins=item.get("aliquota_cofins"),
                cest=item.get("cest"),
                codigo_beneficio_fiscal=item.get("codigo_beneficio_fiscal"),
            )
            db.add(nfe_item)
            if item.get("produto_id"):
                prod = db.query(Produto).filter(Produto.id == item["produto_id"]).first()
                if prod:
                    prod.estoque = (prod.estoque or 0) - float(item["quantidade"])

        contas_geradas = []
        # Operacao SEM PAGAMENTO (remessa para conserto, consignacao,
        # bonificacao...): a nota documenta circulacao de bem, nao venda. Nao ha
        # o que receber, entao nenhuma cobranca e criada -- nem parcela, nem
        # boleto, mesmo com o "Gerar Cobranca" marcado ou parcelas preenchidas.
        # A razao e a mesma que zera o vPag no payload (tPag 90): se o financeiro
        # ficasse de pe, o valor do bem entraria como receita sem ever existir.
        from services.parcelamento import eh_sem_pagamento
        sem_pagamento = eh_sem_pagamento(forma_pagamento)
        quer_cobranca = gerar_cobranca or num_parcelas > 1 or bool(primeiro_vencimento)
        if quer_cobranca and not sem_pagamento:
            from services.parcelamento import gerar_contas_receber, quitar_avista
            try:
                venc = datetime.strptime(primeiro_vencimento, '%Y-%m-%d').date() if primeiro_vencimento else (
                    datetime.strptime(data_emissao, '%Y-%m-%d').date() if data_emissao else date.today())
            except ValueError:
                venc = date.today()
            contas_geradas = gerar_contas_receber(
                db,
                cliente_id=cliente.id,
                descricao=f"NFe Avulsa #{numero_nfe}",
                valor_total=total,
                primeiro_vencimento=venc,
                num_parcelas=num_parcelas,
                intervalo_dias=intervalo_dias,
                forma_pagamento=forma_pagamento or "NFe",
                observacao=f"Gerado automaticamente da NFe #{nfe.id}",
                numero_documento=str(numero_nfe),
                nfe_id=nfe.id,
            )
            # Recebimento a vista (incl. cartao): conta gerada JA RECEBIDA (PAGO),
            # constando nos relatorios de recebimento sem virar 'a receber' pendente.
            quitar_avista(contas_geradas, forma_pagamento or "NFe")

        db.commit()
        msg = f"Rascunho NFe #{numero_nfe} salvo! Revise antes de transmitir."
        if contas_geradas:
            msg += f" {len(contas_geradas)} cobrança(s) gerada(s)."
        elif sem_pagamento:
            msg += " Sem cobrança (tPag 90 — Sem Pagamento)."
            if quer_cobranca:
                msg += " A cobrança foi ignorada: não há o que receber nessa operação."
        # Emissão imediata de TODOS os boletos das parcelas (Sicoob)
        if contas_geradas and forma_pagamento == "boleto":
            from services.parcelamento import emitir_boletos_contas
            ok, erros = emitir_boletos_contas(db, contas_geradas)
            if erros:
                request.session["error"] = f"{ok} boleto(s) emitido(s), com erro(s): " + "; ".join(erros)
            else:
                msg += f" {ok} boleto(s) emitido(s)."
        request.session["message"] = msg
        return RedirectResponse(url=f"/nfe/{nfe.id}/previa", status_code=303)
    except Exception as e:
        db.rollback()
        request.session["error"] = f"Erro ao salvar rascunho NFe: {str(e)}"
        return RedirectResponse(url="/nfe/emitir/avulsa", status_code=303)


def _validar_rascunho(nfe, cliente, empresa) -> list:
    erros = []
    if not cliente:
        erros.append("Cliente não informado")
        return erros
    if not cliente.nome:
        erros.append("Nome do cliente é obrigatório")
    if not cliente.cpf_cnpj:
        erros.append("CPF/CNPJ do cliente é obrigatório")
    if not cliente.endereco or not cliente.bairro or not cliente.cidade or not cliente.estado:
        erros.append("Endereço completo do cliente é obrigatório (logradouro, bairro, cidade, UF)")
    if not cliente.codigo_ibge:
        erros.append("Código IBGE do município do cliente é obrigatório")
    if not empresa.codigo_ibge:
        erros.append("Código IBGE da empresa é obrigatório (configure em Configurações)")
    if not nfe.itens or len(nfe.itens) == 0:
        erros.append("NFe deve ter pelo menos 1 item")
    for i, item in enumerate(nfe.itens):
        ncm = (item.ncm or "").replace(".", "")
        if not ncm or ncm == "99999999":
            erros.append(f"Item #{i+1} ({item.descricao}): NCM é obrigatório")
        elif len(ncm) != 8:
            erros.append(f"Item #{i+1} ({item.descricao}): NCM deve ter 8 dígitos (atual: {ncm})")
        if not item.cfop:
            erros.append(f"Item #{i+1} ({item.descricao}): CFOP é obrigatório")
    from services.parcelamento import eh_sem_pagamento
    if float(nfe.valor_frete or 0) > 0 and eh_sem_pagamento(nfe.forma_pagamento):
        erros.append(
            "Frete não pode ser informado em operação sem pagamento (tPag 90)."
        )
    return erros


@router.get("/distribuicao")
def nfe_distribuicao(
    request: Request, db: Session = Depends(get_db),
    data_inicio: str = Query(""), data_fim: str = Query(""),
    tipo: str = Query(""), reiniciar: bool = Query(False), retorno: str = Query(""),
    sort: str = Query("dhEmi"), ordem: str = Query("desc"),
    page_sefaz: int = Query(1, ge=1), per_page_sefaz: int = Query(20, ge=5, le=100),
):
    """Lista NFe (emitidas e recebidas) via SEFAZ (Distribuição DF-e)"""
    from services.nfe_distribuicao import NFeDistribuicaoService
    empresa = db.query(Empresa).first()
    if not empresa or not empresa.cnpj:
        request.session["error"] = "Empresa sem CNPJ configurado"
        return RedirectResponse(url="/nfe", status_code=303)

    from models import NFeDistribuida
    try:
        if reiniciar:
            # Reinicia o cursor para baixar todo o histórico da SEFAZ.
            # Atenção: a SEFAZ bloqueia (cStat 656) re-downloads completos
            # feitos em sequência; use apenas quando necessário (após ~1h).
            empresa.nfe_ultnsu = None
            db.commit()

        service = NFeDistribuicaoService(empresa, db=db)
        notas = service.listar_nfe(empresa.cnpj)
        cnpj_clean = re.sub(r'\D', '', empresa.cnpj)

        # Backfill XML para registros antigos que estão sem
        from models import NFeDistribuida as NFeDist
        sem_xml = db.query(NFeDist).filter(NFeDist.xml.is_(None), NFeDist.chave_acesso.isnot(None)).all()
        for reg in sem_xml:
            try:
                service.consultar_por_chave(empresa.cnpj, reg.chave_acesso)
            except Exception as e:
                logger.warning(f"Backfill XML falhou {reg.chave_acesso}: {e}")

        # Recarrega dados após backfill
        todas = db.query(NFeDistribuida).order_by(NFeDistribuida.nsu.desc()).all()
        previstos = set()
        notas_local = []
        for n in todas:
            chave = n.chave_acesso
            if chave in previstos:
                continue
            previstos.add(chave)
            emit_clean = re.sub(r'\D', '', n.emitente_cnpj or '')
            dest_clean = re.sub(r'\D', '', n.destinatario_cnpj or '')
            if emit_clean == cnpj_clean:
                tipo_n = 'emitida'
            elif dest_clean == cnpj_clean:
                tipo_n = 'recebida'
            else:
                tipo_n = 'outra'
            notas_local.append({
                'chaveAcesso': chave,
                'numero': n.numero,
                'dhEmi': n.dh_emi,
                'valor': n.valor,
                'emitente_nome': n.emitente_nome,
                'emitente_cnpj': n.emitente_cnpj,
                'destinatario_nome': n.destinatario_nome,
                'destinatario_cnpj': n.destinatario_cnpj,
                'NSU': n.nsu,
                'schema': n.schema_nfe,
                'tipo': tipo_n,
                'xml': n.xml,
            })

        # Inclui NFes emitidas localmente (tabela nfe) como 'emitidas'
        from models import NFe as NFeLocal
        for n in db.query(NFeLocal).options(joinedload(NFeLocal.cliente)).filter(
            NFeLocal.status.in_(['issued', 'cancelled']),
            NFeLocal.chave_acesso.isnot(None),
        ).all():
            if n.chave_acesso in previstos:
                continue
            previstos.add(n.chave_acesso)
            dh_emi = n.data_emissao.strftime('%Y-%m-%dT%H:%M:%S') if n.data_emissao else ''
            notas_local.append({
                'chaveAcesso': n.chave_acesso,
                'id': n.id,
                'numero': str(n.numero),
                'dhEmi': dh_emi,
                'valor': n.valor_total,
                'emitente_nome': empresa.razao_social,
                'emitente_cnpj': empresa.cnpj,
                'destinatario_nome': n.cliente.nome if n.cliente else '',
                'destinatario_cnpj': n.cliente.cpf_cnpj if n.cliente else '',
                'NSU': '',
                'schema': '',
                'tipo': 'emitida',
                'xml': '',
            })

        if data_inicio:
            notas_local = [n for n in notas_local if (n.get('dhEmi') or '')[:10] >= data_inicio]
        if data_fim:
            notas_local = [n for n in notas_local if (n.get('dhEmi') or '')[:10] <= data_fim]
        if tipo:
            notas_local = [n for n in notas_local if n.get('tipo') == tipo]
        rev = ordem == "desc"
        if sort == "contraparte":
            notas_local.sort(key=lambda x: (x.get('emitente_nome') or x.get('destinatario_nome') or '').lower(), reverse=rev)
        elif sort == "numero":
            notas_local.sort(key=lambda x: int(x.get('numero') or 0) if (x.get('numero') or '').isdigit() else x.get('numero') or '', reverse=rev)
        elif sort == "valor":
            notas_local.sort(key=lambda x: x.get('valor') or 0, reverse=rev)
        else:
            notas_local.sort(key=lambda x: x.get('dhEmi') or '', reverse=rev)
        emitidas = [n for n in notas_local if n.get('tipo') == 'emitida']
        recebidas = [n for n in notas_local if n.get('tipo') == 'recebida']

        # Sincroniza as emitidas para a tabela principal nfe (unifica a listagem, igual NFSe)
        for n in emitidas:
            chave = n.get('chaveAcesso')
            if not chave:
                continue
            existente = db.query(NFe).filter(NFe.chave_acesso == chave).first()
            if existente:
                # Backfill: preenche destinatário e vincula cliente se ainda vazio
                if not existente.destinatario_nome:
                    existente.destinatario_nome = n.get('destinatario_nome')
                if not existente.destinatario_cpf_cnpj:
                    existente.destinatario_cpf_cnpj = n.get('destinatario_cnpj')
                if not existente.cliente_id:
                    cli = _resolver_cliente_nfe(db, n.get('destinatario_cnpj'), n.get('destinatario_nome'))
                    if cli:
                        existente.cliente_id = cli.id
                continue
            nf = NFe()
            nf.chave_acesso = chave
            try:
                nf.numero = int(n.get('numero') or 0)
            except (ValueError, TypeError):
                nf.numero = 0
            nf.serie = 1
            nf.status = 'cancelled' if n.get('cancelada') else 'issued'
            nf.origem = 'importada'
            nf.valor_total = float(n.get('valor') or 0)
            nf.xml_text = n.get('xml')
            nf.destinatario_nome = n.get('destinatario_nome')
            nf.destinatario_cpf_cnpj = n.get('destinatario_cnpj')
            dh = n.get('dhEmi')
            if dh:
                for fmt in ('%Y-%m-%dT%H:%M:%S', '%Y-%m-%d %H:%M:%S', '%Y-%m-%d'):
                    try:
                        nf.data_emissao = datetime.strptime(dh[:19], fmt)
                        break
                    except Exception:
                        continue
            cli = _resolver_cliente_nfe(db, n.get('destinatario_cnpj'), n.get('destinatario_nome'))
            if cli:
                nf.cliente_id = cli.id
            db.add(nf)
        db.commit()

        # Emitidas SEFAZ ficam unificadas na listagem principal (/nfe);
        # recebidas têm página dedicada (/nfe/recebidas)
        ambiente = "Homologação" if service.tpAmb == 2 else "Produção"
        detalhe = ""
        if (len(emitidas) + len(recebidas)) == 0:
            dica = ""
            if service.ultimo_cstat == '656':
                dica = " | A SEFAZ bloqueia re-download completo: aguarde ~1h e use 'Reiniciar' (ou clique Buscar SEFAZ mais tarde para consulta incremental)"
            detalhe = (f" | SEFAZ cStat={service.ultimo_cstat or '-'} "
                       f"({service.ultimo_motivo or 'sem resposta'}) | Ambiente={ambiente} | "
                       f"cUFAutor=50 (MS - Mato Grosso do Sul, correto) | "
                       f"ultNSU={empresa.nfe_ultnsu or '000000000000000'}{dica}")
        if tipo == 'emitida':
            msg = f"SEFAZ: {len(emitidas)} NFe emitidas sincronizadas na listagem principal{detalhe}"
        elif tipo == 'recebida':
            msg = f"SEFAZ: {len(recebidas)} NFe recebidas importadas{detalhe}"
        else:
            msg = f"SEFAZ: {len(emitidas)} emitidas e {len(recebidas)} recebidas{detalhe}"
        if tipo == 'recebida' or retorno == 'recebidas':
            request.session["message"] = msg
            return RedirectResponse(url=f"/nfe/recebidas?data_inicio={data_inicio}&data_fim={data_fim}", status_code=303)
        request.session["message"] = msg
        return RedirectResponse(url="/nfe", status_code=303)
    except Exception as e:
        msg = str(e)
        if "Invalid password" in msg or "PKCS12" in msg:
            request.session["error"] = "Erro SEFAZ: Certificado digital inválido (senha incorreta ou arquivo corrompido). Verifique a senha do certificado A1 nas Configurações."
        else:
            request.session["error"] = f"Erro SEFAZ: {msg}"
        return RedirectResponse(url="/nfe", status_code=303)


@router.post("/importar-chave")
def importar_nfe_por_chave(
    request: Request, db: Session = Depends(get_db),
    chave_acesso: str = Form(...),
):
    """Importa uma NFe pela chave de acesso via SEFAZ (consChNFe)"""
    from services.nfe_distribuicao import NFeDistribuicaoService
    empresa = db.query(Empresa).first()
    if not empresa or not empresa.cnpj:
        request.session["error"] = "Empresa sem CNPJ configurado"
        return RedirectResponse(url="/nfe", status_code=303)
    try:
        service = NFeDistribuicaoService(empresa, db=db)
        resultado = service.consultar_por_chave(empresa.cnpj, chave_acesso)
        request.session["message"] = f"NFe {resultado.get('numero', '')} importada com sucesso!"
    except Exception as e:
        request.session["error"] = f"Erro ao importar: {str(e)}"
    return RedirectResponse(url="/nfe/recebidas", status_code=303)


def _resolver_cliente_nfe(db, doc, nome):
    """Vincula um Cliente à NFe pelo CNPJ/CPF, com fallback pelo nome
    (caso o cadastro tenha divergência ou o cliente ainda não exista)."""
    doc_clean = re.sub(r'\D', '', doc or '')
    if doc_clean:
        cliente = db.query(Cliente).filter(
            Cliente.cpf_cnpj != None, Cliente.cpf_cnpj.like(f"%{doc_clean}%")
        ).first()
        if cliente:
            return cliente
    if nome:
        nome_l = re.sub(r'\s+', ' ', str(nome).strip().lower())
        for c in db.query(Cliente).filter(Cliente.nome != None).all():
            if re.sub(r'\s+', ' ', (c.nome or '').strip().lower()) == nome_l:
                return c
    return None


@router.post("/importar-xml")
def importar_nfe_xml(
    request: Request, db: Session = Depends(get_db),
    xml_file: UploadFile = File(...),
):
    """Importa uma NFe a partir do upload de um arquivo XML"""
    from services.nfe_distribuicao import NFeDistribuicaoService
    empresa = db.query(Empresa).first()
    if not empresa:
        request.session["error"] = "Empresa não configurada"
        return RedirectResponse(url="/nfe", status_code=303)
    try:
        xml_str = xml_file.file.read().decode('utf-8')

        # Evento de cancelamento (procEventoNFe): marca a NFe existente como cancelada
        if 'procEvento' in xml_str or 'infEvento' in xml_str:
            m_chave = re.search(r'<chNFe>(\d+)</chNFe>', xml_str)
            m_tipo = re.search(r'<tpEvento>(\d+)</tpEvento>', xml_str)
            if m_chave and m_tipo and m_tipo.group(1) == '110111':
                chave_cancel = m_chave.group(1)
                nf_cancel = db.query(NFe).filter(NFe.chave_acesso == chave_cancel).first()
                if nf_cancel:
                    nf_cancel.status = 'cancelado'
                    if not nf_cancel.origem:
                        nf_cancel.origem = 'importada'
                    db.commit()
                    request.session["message"] = f"NFe {nf_cancel.numero} marcada como cancelada (evento de cancelamento importado)"
                else:
                    request.session["error"] = f"NFe com chave {chave_cancel} não encontrada para cancelar"
                return RedirectResponse(url="/nfe", status_code=303)

        service = NFeDistribuicaoService(empresa, db=db)
        resultado = service.importar_xml(xml_str)

        # Salva/atualiza na tabela principal 'nfe' para aparecer na listagem
        chave = resultado.get('chaveAcesso')
        dest_nome = resultado.get('destinatario_nome')
        dest_doc = resultado.get('destinatario_cnpj')
        nf = db.query(NFe).filter(NFe.chave_acesso == chave).first() if chave else None
        if nf:
            if not nf.xml_text:
                nf.xml_text = xml_str
            if nf.status not in ('issued', 'cancelled'):
                nf.status = 'issued'
            if not nf.destinatario_nome:
                nf.destinatario_nome = dest_nome
            if not nf.destinatario_cpf_cnpj:
                nf.destinatario_cpf_cnpj = dest_doc
            nf.origem = 'importada'
            if not nf.cliente_id:
                cli = _resolver_cliente_nfe(db, dest_doc, dest_nome)
                if cli:
                    nf.cliente_id = cli.id
        else:
            nf = NFe()
            nf.chave_acesso = chave
            try:
                nf.numero = int(re.sub(r'\D', '', str(resultado.get('numero') or '')) or 0)
            except (ValueError, TypeError):
                nf.numero = 0
            nf.serie = 1
            nf.status = 'issued'
            nf.origem = 'importada'
            nf.valor_total = float(resultado.get('valor') or 0)
            nf.xml_text = xml_str
            nf.destinatario_nome = dest_nome
            nf.destinatario_cpf_cnpj = dest_doc
            dh = resultado.get('dhEmi')
            if dh:
                for fmt in ('%Y-%m-%dT%H:%M:%S', '%Y-%m-%d %H:%M:%S', '%Y-%m-%d'):
                    try:
                        nf.data_emissao = datetime.strptime(str(dh)[:19], fmt)
                        break
                    except Exception:
                        continue
            cli = _resolver_cliente_nfe(db, dest_doc, dest_nome)
            if cli:
                nf.cliente_id = cli.id
            db.add(nf)
        db.commit()
        # Sincroniza o contador de numeração para NÃO reutilizar um número já
        # existente/importado (evita nova duplicata na próxima emissão).
        try:
            num = int(re.sub(r'\D', '', str(getattr(nf, 'numero', '') or '') or 0))
            if num > (empresa.ultimo_numero_nfe or 0):
                empresa.ultimo_numero_nfe = num
                db.commit()
        except Exception as e:
            logger.warning(f"Falha ao sincronizar ultimo_numero_nfe na importação: {e}")
        request.session["message"] = f"NFe {resultado.get('numero', '')} importada do XML com sucesso!"
    except Exception as e:
        db.rollback()
        request.session["error"] = f"Erro ao importar XML: {str(e)}"
    return RedirectResponse(url="/nfe", status_code=303)


@router.get("/dist-xml/{chave_acesso}")
def nfe_dist_xml(request: Request, chave_acesso: str, db: Session = Depends(get_db)):
    from fastapi.responses import Response
    from models import NFeDistribuida
    n = db.query(NFeDistribuida).filter(NFeDistribuida.chave_acesso == chave_acesso).first()
    if n and n.xml:
        return Response(content=n.xml, media_type="application/xml",
                        headers={"Content-Disposition": f"attachment; filename=nfe_{chave_acesso}.xml"})
    return Response(status_code=404, content="XML não encontrado")


@router.get("/dist-pdf/{chave_acesso}")
def nfe_dist_pdf(request: Request, chave_acesso: str, db: Session = Depends(get_db)):
    from models import NFeDistribuida
    import tempfile
    n = db.query(NFeDistribuida).filter(NFeDistribuida.chave_acesso == chave_acesso).first()
    if not n or not n.xml:
        raise HTTPException(status_code=404, detail="XML não encontrado")

    tmp = tempfile.NamedTemporaryFile(delete=False, suffix='.pdf')
    try:
        from brazilfiscalreport.danfe import Danfe, DanfeConfig
        config = DanfeConfig(logo=None)
        danfe = Danfe(xml=n.xml, config=config)
        danfe.output(tmp.name)
        with open(tmp.name, 'rb') as f:
            pdf_bytes = f.read()
        return Response(content=pdf_bytes, media_type="application/pdf",
                        headers={"Content-Disposition": f"inline; filename=nfe_{n.numero or chave_acesso[:8]}.pdf"})
    finally:
        if os.path.exists(tmp.name):
            os.unlink(tmp.name)
    return Response(status_code=500, content="Erro ao gerar PDF")


@router.get("/{nfe_id}/previa")
def ver_previa(request: Request, nfe_id: int, db: Session = Depends(get_db)):
    empresa = db.query(Empresa).first()
    nfe = db.query(NFe).options(
        joinedload(NFe.itens), joinedload(NFe.pedido), joinedload(NFe.cliente),
        joinedload(NFe.os)
    ).filter(NFe.id == nfe_id).first()
    if not nfe:
        request.session["error"] = "NFe não encontrada"
        return RedirectResponse(url="/nfe", status_code=303)
    if nfe.status in ("issued", "cancelled"):
        request.session["error"] = "NFe já foi transmitida"
        return RedirectResponse(url=f"/nfe/{nfe_id}", status_code=303)

    FORMA_PAGAMENTO_LABELS = {
        "dinheiro": "Dinheiro",
        "pix": "PIX",
        "boleto": "Boleto",
        "cartao_credito": "Cartão de Crédito",
        "cartao_debito": "Cartão de Débito",
        "transferencia": "Transferência",
        "cheque": "Cheque",
        "aprazo": "A prazo",
        "avista": "À vista",
        "outro": "Outro",
        "sem_pagamento": "Sem Pagamento (tPag 90)",
    }
    fp = nfe.forma_pagamento
    forma_pagamento_label = FORMA_PAGAMENTO_LABELS.get(fp, "À vista / Dinheiro") if fp else "À vista / Dinheiro"

    erros = _validar_rascunho(nfe, nfe.cliente or (nfe.pedido.cliente if nfe.pedido else None), empresa)
    from models import Transportadora, StatusConta as _StatusConta
    transportadoras = db.query(Transportadora).order_by(Transportadora.nome).all()
    # Cobrancas vinculadas a esta NFe (por nfe_id), ao pedido de origem ou a
    # consolidacao (cobranca agrupada NFe + NFSe).
    _status_ativos = ~ContaReceber.status.in_([_StatusConta.EXCLUIDO, _StatusConta.CANCELADO])
    _filtros_cobranca = [ContaReceber.nfe_id == nfe.id]
    if nfe.pedido_id:
        _filtros_cobranca.append(ContaReceber.pedido_id == nfe.pedido_id)
    if nfe.consolidacao_id:
        _filtros_cobranca.append(ContaReceber.consolidacao_id == nfe.consolidacao_id)
    cobrancas = db.query(ContaReceber).filter(
        or_(*_filtros_cobranca), _status_ativos,
    ).order_by(ContaReceber.numero_parcela).all()
    cobranca = cobrancas[0] if cobrancas else None
    return request.app.state.templates.TemplateResponse(request, 
        "nfe/previa.html",
        {"request": request, "nfe": nfe, "empresa": empresa,
         "transportadoras": transportadoras,
         "forma_pagamento_label": forma_pagamento_label,
         "erros": erros, "STATUS_LABELS": STATUS_LABELS,
         "cobranca": cobranca,
         "vencimento_sugerido": _vencimento_previsto_nfe(db, nfe),
         "messages": _get_messages(request)}
    )


@router.post("/{nfe_id}/transporte")
def atualizar_transporte_nfe(
    request: Request, nfe_id: int, db: Session = Depends(get_db),
    valor_frete: float = Form(0.0),
    transportadora_id: Optional[str] = Form(None),
    modalidade_frete: Optional[int] = Form(None),
):
    nfe = db.query(NFe).options(joinedload(NFe.itens)).filter(NFe.id == nfe_id).first()
    if not nfe:
        request.session["error"] = "NFe não encontrada"
        return RedirectResponse(url="/nfe", status_code=303)
    if nfe.status in ("issued", "cancelled", "queued"):
        request.session["error"] = "NFe já transmitida; não é possível alterar o transporte."
        return RedirectResponse(url=f"/nfe/{nfe_id}/previa", status_code=303)

    frete_novo = Decimal(str(valor_frete or 0)).quantize(Decimal("0.01"))
    if frete_novo < 0:
        request.session["error"] = "O valor do frete não pode ser negativo."
        return RedirectResponse(url=f"/nfe/{nfe_id}/previa", status_code=303)

    from services.parcelamento import eh_sem_pagamento
    if frete_novo > 0 and eh_sem_pagamento(nfe.forma_pagamento):
        request.session["error"] = (
            "Não é possível informar frete em operação sem pagamento (tPag 90). "
            "Altere a forma de pagamento antes."
        )
        return RedirectResponse(url=f"/nfe/{nfe_id}/previa", status_code=303)

    modalidade = modalidade_frete if modalidade_frete is not None else nfe.modalidade_frete
    try:
        modalidade = int(modalidade if modalidade is not None else 9)
    except (TypeError, ValueError):
        modalidade = 9
    if modalidade not in (0, 1, 2, 3, 4, 9):
        modalidade = 9
    # Frete > 0 exige ocorrência de transporte. Sem escolha explícita (ou com
    # "9 - Sem Transporte"), assume CIF (0 - Remetente).
    if frete_novo > 0 and modalidade == 9:
        modalidade = 0

    total_antigo = Decimal(str(nfe.valor_total or 0))
    nfe.valor_frete = frete_novo
    nfe.modalidade_frete = modalidade
    nfe.transportadora_id = int(transportadora_id) if transportadora_id else None
    nfe.valor_total = _recalcular_total_nfe(nfe)

    ok, erro = _sincronizar_cobranca_frete_nfe(db, nfe, nfe.valor_total - total_antigo)
    if not ok:
        db.rollback()
        request.session["error"] = erro
        return RedirectResponse(url=f"/nfe/{nfe_id}/previa", status_code=303)

    db.commit()
    request.session["message"] = "Frete/Transportadora atualizados!"
    return RedirectResponse(url=f"/nfe/{nfe_id}/previa", status_code=303)


@router.post("/{nfe_id}/observacoes")
def atualizar_observacoes_nfe(
    request: Request, nfe_id: int, db: Session = Depends(get_db),
    observacoes: str = Form(""),
    suprimir_ibpt: bool = Form(False),
):
    """Edita as informacoes complementares (infCpl) de um rascunho.

    Existe para nao obrigar o usuario a passar pelo formulario de edicao
    completo so para ajustar o texto que sai na nota. Sem texto padrao: cada
    operacao tem a sua observacao.
    """
    nfe = db.query(NFe).filter(NFe.id == nfe_id).first()
    if not nfe:
        request.session["error"] = "NFe não encontrada"
        return RedirectResponse(url="/nfe", status_code=303)
    if nfe.status in ("issued", "cancelled"):
        request.session["error"] = "NFe já transmitida; não é possível alterar as observações."
        return RedirectResponse(url=f"/nfe/{nfe_id}", status_code=303)

    texto = (observacoes or "").strip()
    if len(texto) > _LIMITE_OBSERVACAO_NFE:
        request.session["error"] = (
            f"As observações devem ter no máximo {_LIMITE_OBSERVACAO_NFE} caracteres."
        )
        return RedirectResponse(url=f"/nfe/{nfe_id}/previa", status_code=303)

    nfe.observacoes = texto or None
    nfe.suprimir_ibpt = (
        suprimir_ibpt if isinstance(suprimir_ibpt, bool) else bool(nfe.suprimir_ibpt)
    )
    db.commit()
    request.session["message"] = "Observações atualizadas!"
    return RedirectResponse(url=f"/nfe/{nfe_id}/previa", status_code=303)


@router.post("/{nfe_id}/referencia")
def atualizar_referencia_nfe(
    request: Request, nfe_id: int, db: Session = Depends(get_db),
    nfe_referenciada: str = Form(""),
):
    """Edita a NF-e de remessa referenciada no cabecalho de um rascunho.

    Separado das observacoes para deixar claro que a chave vira
    <NFref><refNFe> no XML. Vazio limpa a referencia; nota ja transmitida nao
    pode ser alterada.
    """
    nfe = db.query(NFe).filter(NFe.id == nfe_id).first()
    if not nfe:
        request.session["error"] = "NFe não encontrada"
        return RedirectResponse(url="/nfe", status_code=303)
    if nfe.status in ("issued", "cancelled"):
        request.session["error"] = "NFe já transmitida; não é possível alterar a referência."
        return RedirectResponse(url=f"/nfe/{nfe_id}", status_code=303)

    chave, erro = _resolver_nfe_referenciada(nfe_referenciada)
    if erro:
        request.session["error"] = erro
        return RedirectResponse(url=f"/nfe/{nfe_id}/previa", status_code=303)
    if chave and (nfe.finalidade or "normal") in ("devolucao", "credito"):
        request.session["error"] = (
            "Em nota de devolução/crédito a NF-e original deve ser referenciada por "
            "item (<DFeReferenciado>), não no cabeçalho."
        )
        return RedirectResponse(url=f"/nfe/{nfe_id}/previa", status_code=303)

    nfe.nfe_referenciada = chave
    db.commit()
    request.session["message"] = (
        "NF-e de remessa referenciada atualizada!" if chave
        else "Referência de NF-e removida."
    )
    return RedirectResponse(url=f"/nfe/{nfe_id}/previa", status_code=303)


@router.get("/{nfe_id}/editar")
def editar_nfe_form(request: Request, nfe_id: int, db: Session = Depends(get_db)):
    empresa = db.query(Empresa).first()
    if not empresa or not empresa.notaas_api_key:
        request.session["error"] = "API Key NotaAs não configurada"
        return RedirectResponse(url="/nfe/config", status_code=303)
    nfe = db.query(NFe).options(
        joinedload(NFe.itens), joinedload(NFe.cliente)
    ).filter(NFe.id == nfe_id).first()
    if not nfe:
        request.session["error"] = "NFe não encontrada"
        return RedirectResponse(url="/nfe", status_code=303)
    from services.numeracao import nota_rejeitada_nfe
    if nfe.status != "rascunho" and not nota_rejeitada_nfe(nfe):
        request.session["error"] = "Só é possível editar NFe em rascunho ou rejeitada pela SEFAZ"
        return RedirectResponse(url=f"/nfe/{nfe_id}", status_code=303)

    itens_json = json.dumps([{
        "produto_id": i.produto_id,
        "descricao": i.descricao,
        "ncm": i.ncm,
        "unidade": i.unidade,
        "quantidade": float(i.quantidade) if i.quantidade else 0,
        "preco_unitario": float(i.preco_unitario) if i.preco_unitario else 0,
    } for i in nfe.itens])

    # Desconto ja aplicado: vDesc dos itens (criterio atual). Notas antigas
    # tiveram o desconto "enterrado" no preco unitario, entao cai no fallback
    # (bruto dos itens - (valor_total - frete)) e o valor reaparece na tela.
    total_bruto = float(sum(i.preco_unitario * i.quantidade for i in nfe.itens))
    desconto_itens = sum(float(i.desconto or 0) for i in nfe.itens)
    total_sem_frete = float(nfe.valor_total or 0) - float(nfe.valor_frete or 0)
    desconto = round(desconto_itens if desconto_itens > 0 else max(total_bruto - total_sem_frete, 0), 2)

    request.session["nfe_avulsa_cliente_id"] = nfe.cliente_id
    request.session["nfe_avulsa_cfop"] = nfe.cfop
    request.session["nfe_avulsa_natureza"] = nfe.natureza_operacao
    request.session["nfe_avulsa_itens"] = itens_json
    request.session["nfe_avulsa_desconto"] = desconto
    request.session["nfe_avulsa_data_emissao"] = nfe.data_emissao.strftime("%Y-%m-%d") if nfe.data_emissao else ""
    request.session["nfe_avulsa_hora_emissao"] = nfe.data_emissao.strftime("%H:%M") if nfe.data_emissao else ""
    request.session["nfe_avulsa_data_saida"] = nfe.data_saida.strftime("%Y-%m-%d") if nfe.data_saida else ""
    request.session["nfe_avulsa_hora_saida"] = nfe.data_saida.strftime("%H:%M") if nfe.data_saida else ""
    request.session["nfe_avulsa_finalidade"] = nfe.finalidade
    request.session["nfe_avulsa_indicador_presenca"] = nfe.indicador_presenca
    request.session["nfe_avulsa_observacoes"] = nfe.observacoes or ""
    request.session["nfe_avulsa_forma_pagamento"] = nfe.forma_pagamento or ""
    request.session["nfe_avulsa_modalidade_frete"] = nfe.modalidade_frete if nfe.modalidade_frete is not None else 9
    request.session["nfe_avulsa_valor_frete"] = float(nfe.valor_frete or 0)
    request.session["nfe_avulsa_transportadora_id"] = str(nfe.transportadora_id) if nfe.transportadora_id else None
    request.session["nfe_avulsa_suprimir_ibpt"] = bool(nfe.suprimir_ibpt)
    request.session["nfe_avulsa_nfe_referenciada"] = nfe.nfe_referenciada or ""
    return RedirectResponse(url=f"/nfe/emitir/avulsa?editar={nfe.id}", status_code=303)


@router.post("/{nfe_id}/editar")
def editar_nfe_submit(
    request: Request, nfe_id: int, db: Session = Depends(get_db),
    cliente_id: int = Form(...),
    natureza_operacao: str = Form("Venda de mercadoria"),
    cfop: str = Form(None),
    itens_json: str = Form(...),
    desconto: float = Form(0.0),
    data_emissao: str = Form(""),
    hora_emissao: str = Form(""),
    data_saida: str = Form(""),
    hora_saida: str = Form(""),
    finalidade: str = Form("normal"),
    indicador_presenca: int = Form(1),
    forma_pagamento: str = Form(""),
    observacoes: str = Form(""),
    modalidade_frete: Optional[int] = Form(None),
    valor_frete: Optional[float] = Form(None),
    transportadora_id: Optional[str] = Form(None),
    suprimir_ibpt: bool = Form(False),
    nfe_referenciada: str = Form(""),
):
    empresa = db.query(Empresa).first()
    if not empresa or not empresa.notaas_api_key:
        request.session["error"] = "API Key NotaAs não configurada"
        return RedirectResponse(url="/nfe/config", status_code=303)

    nfe = db.query(NFe).options(joinedload(NFe.itens)).filter(NFe.id == nfe_id).first()
    if not nfe:
        request.session["error"] = "NFe não encontrada"
        return RedirectResponse(url="/nfe", status_code=303)
    if nfe.status != "rascunho":
        # Nota rejeitada sem protocolo pode ser corrigida e reenviada; a
        # tentativa recusada não consumiu número na SEFAZ.
        if not _preparar_nfe_rejeitada(db, empresa, nfe):
            request.session["error"] = "NFe não encontrada ou já transmitida"
            return RedirectResponse(url="/nfe", status_code=303)

    cliente = db.query(Cliente).filter(Cliente.id == cliente_id).first()
    if not cliente:
        request.session["error"] = "Cliente não encontrado"
        return RedirectResponse(url=f"/nfe/{nfe_id}/editar", status_code=303)

    try:
        itens_data = json.loads(itens_json)
    except json.JSONDecodeError:
        request.session["error"] = "JSON de itens inválido"
        return RedirectResponse(url=f"/nfe/{nfe_id}/editar", status_code=303)

    if not itens_data:
        request.session["error"] = "Adicione pelo menos um item"
        return RedirectResponse(url=f"/nfe/{nfe_id}/editar", status_code=303)

    from services.parcelamento import eh_sem_pagamento
    if valor_frete is None:
        frete = Decimal(str(nfe.valor_frete or 0)).quantize(Decimal("0.01"))
    else:
        frete = Decimal(str(valor_frete or 0)).quantize(Decimal("0.01"))
    if frete < 0:
        request.session["error"] = "O valor do frete não pode ser negativo."
        return RedirectResponse(url=f"/nfe/{nfe_id}/editar", status_code=303)
    if frete > 0 and eh_sem_pagamento(forma_pagamento or nfe.forma_pagamento):
        request.session["error"] = (
            "Não é possível informar frete em operação sem pagamento (tPag 90). "
            "Altere a forma de pagamento antes."
        )
        return RedirectResponse(url=f"/nfe/{nfe_id}/editar", status_code=303)
    if modalidade_frete is None:
        modalidade_frete = nfe.modalidade_frete
    try:
        modalidade_frete = int(modalidade_frete if modalidade_frete is not None else 9)
    except (TypeError, ValueError):
        modalidade_frete = 9
    if modalidade_frete not in (0, 1, 2, 3, 4, 9):
        modalidade_frete = 9
    if frete > 0 and modalidade_frete == 9:
        modalidade_frete = 0
    # transportadora_id ausente (None) preserva a atual; string vazia limpa.
    if transportadora_id is None:
        transportadora_id = nfe.transportadora_id

    chave_ref, erro_ref = _resolver_nfe_referenciada(nfe_referenciada)
    if erro_ref:
        request.session["error"] = erro_ref
        return RedirectResponse(url=f"/nfe/{nfe_id}/editar", status_code=303)
    if chave_ref and finalidade in ("devolucao", "credito"):
        request.session["error"] = (
            "Em nota de devolução/crédito a NF-e original deve ser referenciada por "
            "item (<DFeReferenciado>), não no cabeçalho. Deixe o campo de referência "
            "em branco ou use o fluxo próprio de devolução."
        )
        return RedirectResponse(url=f"/nfe/{nfe_id}/editar", status_code=303)

    ie = _limpar_doc(cliente.inscricao_estadual) if hasattr(cliente, 'inscricao_estadual') else None
    if not ie and not cliente.isento_ie and cliente.indicador_ie != "nao_contribuinte":
        request.session["nfe_avulsa_editar_id"] = nfe_id
        request.session["nfe_avulsa_cliente_id"] = cliente_id
        request.session["nfe_avulsa_cfop"] = cfop
        request.session["nfe_avulsa_natureza"] = natureza_operacao
        request.session["nfe_avulsa_itens"] = itens_json
        request.session["nfe_avulsa_desconto"] = desconto
        request.session["nfe_avulsa_erro_ie"] = str(cliente.id)
        request.session["nfe_avulsa_data_emissao"] = data_emissao
        request.session["nfe_avulsa_hora_emissao"] = hora_emissao
        request.session["nfe_avulsa_data_saida"] = data_saida
        request.session["nfe_avulsa_hora_saida"] = hora_saida
        request.session["nfe_avulsa_finalidade"] = finalidade
        request.session["nfe_avulsa_indicador_presenca"] = indicador_presenca
        request.session["nfe_avulsa_observacoes"] = observacoes
        request.session["nfe_avulsa_modalidade_frete"] = modalidade_frete
        request.session["nfe_avulsa_valor_frete"] = float(frete)
        request.session["nfe_avulsa_transportadora_id"] = transportadora_id
        request.session["nfe_avulsa_suprimir_ibpt"] = _resolver_suprimir_ibpt(
            suprimir_ibpt, cfop, empresa
        )
        request.session["nfe_avulsa_nfe_referenciada"] = nfe_referenciada
        return RedirectResponse(url=f"/nfe/emitir/avulsa?editar={nfe_id}", status_code=303)

    itens_nfe = []
    for item in itens_data:
        prod_id = item.get("produto_id")
        origem = 0
        if prod_id:
            prod = db.query(Produto).filter(Produto.id == prod_id).first()
            if prod:
                origem = prod.origem or 0
        itens_nfe.append({
            "produto_id": prod_id,
            "variacao_id": item.get("variacao_id"),
            "descricao": item.get("descricao", ""),
            "ncm": item.get("ncm") or "99999999",
            "unidade": item.get("unidade", "UN"),
            "quantidade": Decimal(str(item.get("quantidade", 1))),
            "preco_unitario": Decimal(str(item.get("preco_unitario", 0))),
            "origem": origem,
        })

    # Mesmo criterio da criacao: desconto vira vDesc por item (preco unitario
    # intacto). Antes aqui o desconto era "enterrado" no preco unitario, o que
    # divergia da emissao e fazia o desconto desaparecer ao reeditar.
    from services.desconto import distribuir_desconto, total_bruto as _total_bruto
    bruto = _total_bruto(itens_nfe)
    desconto_aplicado = distribuir_desconto(itens_nfe, desconto)

    try:
        total_antigo = Decimal(str(nfe.valor_total or 0))
        total = bruto - desconto_aplicado + frete

        for old_item in nfe.itens:
            if old_item.produto_id:
                prod_old = db.query(Produto).filter(Produto.id == old_item.produto_id).first()
                if prod_old:
                    prod_old.estoque = (prod_old.estoque or 0) + float(old_item.quantidade)
            db.delete(old_item)

        nfe.cliente_id = cliente.id
        nfe.natureza_operacao = natureza_operacao
        nfe.cfop = cfop or empresa.cfop_padrao
        nfe.valor_total = total
        _dt_emissao = _parse_nfe_datetime(data_emissao, hora_emissao)
        nfe.data_emissao = _dt_emissao
        nfe.data_saida = _ajustar_data_saida(
            _dt_emissao, _parse_nfe_datetime(data_saida, hora_saida)
        )
        nfe.finalidade = finalidade
        nfe.indicador_presenca = indicador_presenca
        if forma_pagamento:
            nfe.forma_pagamento = forma_pagamento
        nfe.modalidade_frete = modalidade_frete
        nfe.valor_frete = frete
        nfe.transportadora_id = int(transportadora_id) if transportadora_id else None
        nfe.observacoes = observacoes or None
        nfe.suprimir_ibpt = _resolver_suprimir_ibpt(suprimir_ibpt, cfop, empresa)
        nfe.nfe_referenciada = chave_ref
        db.flush()

        ok, erro_cobranca = _sincronizar_cobranca_frete_nfe(db, nfe, total - total_antigo)
        if not ok:
            raise ValueError(erro_cobranca)

        for item in itens_nfe:
            nfe_item = NFeItem(
                nfe_id=nfe.id,
                produto_id=item.get("produto_id"),
                variacao_id=item.get("variacao_id"),
                descricao=item["descricao"],
                ncm=item["ncm"],
                cfop=cfop or empresa.cfop_padrao,
                unidade=item["unidade"],
                quantidade=item["quantidade"],
                preco_unitario=item["preco_unitario"],
                total=item["preco_unitario"] * item["quantidade"],
                desconto=item.get("desconto") or Decimal("0"),
                cst=item.get("cst"),
                csosn=item.get("csosn"),
                aliquota_icms=item.get("aliquota_icms"),
                aliquota_pis=item.get("aliquota_pis"),
                aliquota_cofins=item.get("aliquota_cofins"),
                cest=item.get("cest"),
                codigo_beneficio_fiscal=item.get("codigo_beneficio_fiscal"),
            )
            db.add(nfe_item)
            if item.get("produto_id"):
                prod = db.query(Produto).filter(Produto.id == item["produto_id"]).first()
                if prod:
                    prod.estoque = (prod.estoque or 0) - float(item["quantidade"])

        db.commit()
        request.session["message"] = f"Rascunho NFe #{nfe.numero} atualizado!"
        return RedirectResponse(url=f"/nfe/{nfe.id}/previa", status_code=303)
    except Exception as e:
        db.rollback()
        request.session["error"] = f"Erro ao atualizar rascunho: {str(e)}"
        return RedirectResponse(url=f"/nfe/{nfe_id}/editar", status_code=303)


@router.post("/{nfe_id}/gerar-cobranca")
def gerar_cobranca_nfe(request: Request, nfe_id: int, db: Session = Depends(get_db),
                       num_parcelas: int = Form(1),
                       primeiro_vencimento: str = Form(""),
                       intervalo_dias: int = Form(30)):
    nfe = db.query(NFe).options(
        joinedload(NFe.pedido),
    ).filter(NFe.id == nfe_id).first()
    if not nfe:
        request.session["error"] = "NFe não encontrada"
        return RedirectResponse(url="/nfe", status_code=303)

    if nfe.status in ("rascunho", "pendente", "queued", "error"):
        request.session["error"] = "Não é possível gerar cobrança de uma NFe em rascunho/rejeitada. Emita a nota primeiro."
        return RedirectResponse(url=f"/nfe/{nfe_id}", status_code=303)

    if nfe.os_id:
        request.session["error"] = (
            f"A cobrança da NFe de OS é gerada na tela da Ordem de Serviço #{nfe.os_id}, "
            "onde NFe e NFSe podem ser agrupadas em uma única cobrança/boleto."
        )
        return RedirectResponse(url=f"/nfe/{nfe_id}", status_code=303)

    if nfe.consolidacao_id:
        request.session["error"] = (
            f"A cobrança da NFe da consolidação #{nfe.consolidacao_id} é gerada na tela "
            "da consolidação, onde NFe e NFSe são agrupadas em uma única conta/boleto "
            "(ou cobradas separadamente, se necessário)."
        )
        return RedirectResponse(url=f"/nfe/{nfe_id}", status_code=303)

    cobranca_existente = db.query(ContaReceber).filter(
        ContaReceber.nfe_id == nfe.id,
        ContaReceber.status.notin_([StatusConta.CANCELADO, StatusConta.EXCLUIDO]),
    ).first()
    if cobranca_existente:
        request.session["error"] = "Cobrança já existe para esta NFe"
        return RedirectResponse(url=f"/nfe/{nfe_id}", status_code=303)

    from services.parcelamento import contas_receber_existentes_para
    if contas_receber_existentes_para(db, nfe=nfe):
        request.session["error"] = "Cobrança já existe para esta NFe (ou para o pedido/consolidação vinculado)"
        return RedirectResponse(url=f"/nfe/{nfe_id}", status_code=303)

    cliente_id = nfe.cliente_id
    if not cliente_id and nfe.pedido:
        cliente_id = nfe.pedido.cliente_id
    if not cliente_id:
        request.session["error"] = "Não foi possível identificar o cliente para gerar cobrança"
        return RedirectResponse(url=f"/nfe/{nfe_id}", status_code=303)

    from services.parcelamento import gerar_contas_receber, contas_receber_existentes_para
    try:
        venc = date.fromisoformat(primeiro_vencimento) if primeiro_vencimento else \
            _vencimento_previsto_nfe(db, nfe)
    except ValueError:
        venc = _vencimento_previsto_nfe(db, nfe)
    if nfe.data_emissao and venc < nfe.data_emissao.date():
        request.session["error"] = (
            f"O vencimento {venc.strftime('%d/%m/%Y')} não pode ser anterior à "
            f"emissão da NFe ({nfe.data_emissao.strftime('%d/%m/%Y')})."
        )
        return RedirectResponse(url=f"/nfe/{nfe_id}", status_code=303)
    contas = gerar_contas_receber(
        db,
        cliente_id=cliente_id,
        descricao=f"NFe #{nfe.numero}",
        valor_total=nfe.valor_total or 0,
        primeiro_vencimento=venc,
        num_parcelas=num_parcelas,
        intervalo_dias=intervalo_dias,
        forma_pagamento=nfe.forma_pagamento or "NFe",
        observacao=f"Gerado manualmente da NFe #{nfe.id}",
        numero_documento=str(nfe.numero),
        nfe_id=nfe.id,
        pedido_id=nfe.pedido_id,
        consolidacao_id=nfe.consolidacao_id or (
            nfe.pedido.consolidacao_id if (nfe.pedido and nfe.pedido.consolidacao_id) else None
        ),
    )
    db.commit()
    request.session["message"] = f"{len(contas)} cobrança(s) gerada(s) com sucesso para NFe #{nfe.numero}!"
    return RedirectResponse(url=f"/nfe/{nfe_id}", status_code=303)


@router.post("/{nfe_id}/excluir")
def excluir_nfe(request: Request, nfe_id: int, db: Session = Depends(get_db)):
    nfe = db.query(NFe).options(joinedload(NFe.itens)).filter(NFe.id == nfe_id).first()
    if not nfe:
        request.session["error"] = "NFe não encontrada"
        return RedirectResponse(url="/nfe", status_code=303)
    if nfe.status in ("issued", "cancelled"):
        request.session["error"] = "NFe já foi transmitida"
        return RedirectResponse(url=f"/nfe/{nfe_id}", status_code=303)

    for item in nfe.itens:
        if item.produto_id:
            prod = db.query(Produto).filter(Produto.id == item.produto_id).first()
            if prod:
                prod.estoque = (prod.estoque or 0) + float(item.quantidade)

    numero_liberado = reverter_numero_nfe(db, db.query(Empresa).first(), nfe)
    db.delete(nfe)
    db.commit()
    request.session["message"] = "NFe excluída com sucesso!"
    if numero_liberado:
        request.session["message"] += f" Numeração liberada: a próxima NFe será a {numero_liberado + 1}."
    return RedirectResponse(url="/nfe", status_code=303)


def _origem_cobranca_nfe(db, nfe):
    """Pedido ou consolidação que define o parcelamento da NFe."""
    if getattr(nfe, "pedido", None) is not None:
        return nfe.pedido
    if getattr(nfe, "consolidacao_id", None):
        return db.query(PedidoConsolidado).get(nfe.consolidacao_id)
    return None


def _vencimento_previsto_nfe(db, nfe):
    """1º vencimento efetivo: origem (pedido/consolidação) ou data de emissão."""
    origem = _origem_cobranca_nfe(db, nfe)
    venc = getattr(origem, "primeiro_vencimento", None) if origem else None
    if venc:
        return venc
    if nfe.data_emissao:
        return nfe.data_emissao.date()
    return getattr(origem, "data", None) or date.today()


def _erro_vencimento_nfe(db, nfe):
    """Impede <dVenc> anterior ao <dhEmi> (rejeição SEFAZ cStat 900 / nOcor 001)."""
    from services.parcelamento import eh_pagamento_a_vista, eh_sem_pagamento
    forma = forma_pagamento_str(nfe.forma_pagamento)
    origem = _origem_cobranca_nfe(db, nfe)
    if not forma and origem is not None:
        forma = forma_pagamento_str(getattr(origem, "forma_pagamento", None))
    if forma and (eh_pagamento_a_vista(forma) or eh_sem_pagamento(forma)):
        return None
    venc = _vencimento_previsto_nfe(db, nfe)
    if nfe.data_emissao and venc and venc < nfe.data_emissao.date():
        return (
            f"Vencimento {venc.strftime('%d/%m/%Y')} é anterior à emissão "
            f"{nfe.data_emissao.strftime('%d/%m/%Y')}. Altere o 1º vencimento "
            "na consolidação/pedido antes de transmitir."
        )
    return None


def _preparar_nfe_rejeitada(db, empresa, nfe):
    """Libera uma NFe rejeitada (sem protocolo) para nova transmissão.

    A tentativa recusada não consumiu número na SEFAZ. Limpa a invoice/chave da
    tentativa e aloca o próximo número, que é o mesmo que o NotaAS usará na nova
    emissão (ele numera pela sequência autorizada, não pelo payload).
    Retorna True quando preparou a nota.
    """
    from services.numeracao import nota_rejeitada_nfe
    if not nota_rejeitada_nfe(nfe):
        return False
    nfe.invoice_id = None
    nfe.chave_acesso = None
    nfe.protocolo = None
    nfe.mensagem_retorno = None
    nfe.status = "rascunho"
    # A nova tentativa e uma emissao nova: dhEmi passa a ser agora. Manter a data
    # da tentativa recusada faria o XML sair com emissao no passado.
    nfe.data_emissao = _agora_local(empresa)
    nfe.numero = proximo_numero_nfe(db, empresa, commit=False)
    return True


def _garantir_cobranca_nfe(db, nfe):
    """Gera ContaReceber para a NFe autorizada se ainda não houver cobrança
    vinculada. Cobre NFe de pedido avulso. NFe de consolidação NÃO cobra aqui:
    a consolidação é o ponto único de cobrança (NFe + NFSe em uma conta/boleto),
    assim como a OS."""
    if nfe.os_id:
        # OS e o ponto unico de cobranca (routers/ordens_servico.py): a tela da OS
        # monta UMA cobranca agrupando NFe + NFSe ou uma por nota (flag
        # cobranca_separada). Cobrar aqui, na transmissao, criaria uma segunda
        # cobranca e quebraria o agrupamento — e o boleto unico da OS.
        return
    if nfe.consolidacao_id:
        # Consolidacao tambem e ponto unico de cobranca (routers/consolidacoes.py):
        # agrupa NFe + NFSe em uma unica conta, com um unico boleto. A cobranca
        # individual de uma nota so e feita manualmente pela tela da consolidacao.
        return
    if not nfe.pedido_id and not nfe.consolidacao_id:
        return
    from services.parcelamento import (
        contas_receber_existentes_para, gerar_contas_receber, eh_pagamento_a_vista,
        eh_sem_pagamento, quitar_avista,
    )
    pedido = nfe.pedido
    cons = db.query(PedidoConsolidado).get(nfe.consolidacao_id) if nfe.consolidacao_id else None
    _forma = forma_pagamento_str(nfe.forma_pagamento) or "NFSe"
    # Operacao sem pagamento (remessa/consignacao/bonificacao): o valor do bem
    # nao e receita, entao nunca vira conta a receber — nem nesta garantia
    # automatica da transmissao.
    if eh_sem_pagamento(_forma):
        return
    # Flag "Gerar Cobranca" e o interruptor mestre do pedido:
    # desligada, nenhuma cobranca automatica (mesmo a prazo). A vista ja nao
    # gera <dup> na NFe (evita cStat 853).
    if (pedido and pedido.gerar_cobranca is False) or (cons and getattr(cons, "gerar_cobranca", None) is False):
        return
    if contas_receber_existentes_para(db, nfe=nfe):
        return
    cliente_id = nfe.cliente_id or (pedido.cliente_id if pedido else None) or (cons.cliente_id if cons else None)
    if not cliente_id:
        return
    # Respeita o parcelamento informado no faturamento (pedido, se houver), em
    # vez de fixar 1 parcela com vencimento = data de hoje.
    num_parcelas = 1
    intervalo_dias = 30
    _origem = pedido or cons
    if _origem:
        num_parcelas = getattr(_origem, "num_parcelas", None) or 1
        intervalo_dias = getattr(_origem, "intervalo_dias", None) or 30
    venc = _vencimento_previsto_nfe(db, nfe)
    # Nunca cria conta com vencimento anterior à emissão: além de gerar boleto
    # vencido, o mesmo valor iria para o <dVenc> da NFe e seria rejeitado.
    if nfe.data_emissao and venc < nfe.data_emissao.date():
        logger.warning(
            "NFe #%s: vencimento %s anterior à emissão %s; ajustado para a emissão",
            nfe.id, venc, nfe.data_emissao.date(),
        )
        venc = nfe.data_emissao.date()
    contas = gerar_contas_receber(
        db,
        cliente_id=cliente_id,
        descricao=f"NFe {nfe.numero or '#' + str(nfe.id)}",
        valor_total=nfe.valor_total or 0,
        primeiro_vencimento=venc,
        num_parcelas=num_parcelas,
        intervalo_dias=intervalo_dias,
        forma_pagamento=_forma,
        numero_documento=str(nfe.numero) if nfe.numero else None,
        pedido_id=nfe.pedido_id,
        nfe_id=nfe.id,
        consolidacao_id=nfe.consolidacao_id,
    )
    # A vista (incl. cartao): conta gerada JA RECEBIDA (PAGO), para constar nos
    # relatorios de recebimento sem virar 'a receber' pendente.
    quitar_avista(contas, _forma)


def _duplicatas_previstas_nfe(db, nfe, forma_pag):
    """Parcelas previstas (em memoria) para o grupo <cobr>/<dup> da NFe.

    A NFe de pedido/consolidacao costuma ser transmitida ANTES de existirem
    ContaReceber (elas so nascem na autorizacao, via _garantir_cobranca_nfe).
    Sem isso, o payload saia sem duplicatas e o XML/DANFE ficava sem as parcelas
    da venda a prazo. Aqui espelhamos o calculo de gerar_contas_receber apenas
    para o XML; as contas de verdade continuam sendo criadas so apos autorizar.

    Retorna None quando nao ha parcelamento a prazo a informar (a vista, sem
    pagamento, "Gerar Cobranca" desligado ou origem sem parcelamento).
    """
    from services.parcelamento import (
        eh_pagamento_a_vista, eh_sem_pagamento, calcular_parcelas,
    )
    if not forma_pag:
        return None
    forma = forma_pagamento_str(forma_pag)
    if eh_pagamento_a_vista(forma) or eh_sem_pagamento(forma):
        return None
    pedido = nfe.pedido
    cons = db.query(PedidoConsolidado).get(nfe.consolidacao_id) if nfe.consolidacao_id else None
    origem = pedido or cons
    if origem is None:
        return None
    # "Gerar Cobranca" continua sendo o interruptor mestre: desligado, nao ha
    # parcelamento a informar (a nota nao gera cobranca automatica).
    if (pedido and pedido.gerar_cobranca is False) or (cons and getattr(cons, "gerar_cobranca", None) is False):
        return None
    try:
        num_parcelas = max(1, int(getattr(origem, "num_parcelas", None) or 1))
    except (TypeError, ValueError):
        num_parcelas = 1
    try:
        intervalo = max(1, int(getattr(origem, "intervalo_dias", None) or 30))
    except (TypeError, ValueError):
        intervalo = 30
    venc = _vencimento_previsto_nfe(db, nfe)
    # O grupo <dup><dVenc> tem que ser >= <dhEmi>, senão a SEFAZ rejeita
    # ("Data de vencimento da parcela ... menor que Data de Emissao"). Não
    # silencia o problema: o usuário precisa escolher um vencimento válido.
    if nfe.data_emissao and venc < nfe.data_emissao.date():
        raise ValueError(
            f"Vencimento {venc.strftime('%d/%m/%Y')} é anterior à emissão "
            f"{nfe.data_emissao.strftime('%d/%m/%Y')}. Altere o 1º vencimento "
            "na consolidação/pedido antes de transmitir."
        )
    valor = nfe.valor_total or 0
    if float(valor) <= 0:
        return None
    parcelas = calcular_parcelas(valor, num_parcelas, venc, intervalo)
    return [
        {
            "numero": f"{int(p['numero']):03d}",
            "vencimento": p["vencimento"].strftime("%Y-%m-%d"),
            "valor": float(p["valor"]),
        }
        for p in parcelas
    ]


@router.post("/{nfe_id}/transmitir")
def transmitir_nfe(request: Request, nfe_id: int, db: Session = Depends(get_db)):
    empresa = db.query(Empresa).first()
    if not empresa or not empresa.notaas_api_key:
        request.session["error"] = "API Key NotaAs não configurada"
        return RedirectResponse(url="/nfe/config", status_code=303)

    # Lock atômico da linha (SEM joins) para serializar submissões concorrentes
    # (duplo clique). joinedload + FOR UPDATE quebra no PostgreSQL ("nullable
    # side of an outer join"), então o lock é feito numa query à parte.
    db.query(NFe).filter(NFe.id == nfe_id).with_for_update().first()

    nfe = db.query(NFe).options(
        joinedload(NFe.itens), joinedload(NFe.pedido), joinedload(NFe.cliente),
        joinedload(NFe.transportadora),
    ).filter(NFe.id == nfe_id).first()
    if not nfe:
        request.session["error"] = "NFe não encontrada"
        return RedirectResponse(url="/nfe", status_code=303)
    # Guarda atômica: with_for_update() serializa submissões concorrentes
    # (duplo clique). Só emitimos se ainda for rascunho e sem invoice_id — ou se
    # for uma rejeição da SEFAZ (sem protocolo), que pode ser reenviada.
    from services.numeracao import nota_rejeitada_nfe
    rejeitada = nota_rejeitada_nfe(nfe)
    if not rejeitada and (nfe.status != "rascunho" or nfe.invoice_id is not None):
        request.session["error"] = "NFe já transmitida ou em processamento"
        return RedirectResponse(url=f"/nfe/{nfe_id}", status_code=303)

    cliente = nfe.cliente or (nfe.pedido.cliente if nfe.pedido else None)
    erros = _validar_rascunho(nfe, cliente, empresa)
    if erros:
        request.session["error"] = "Corrija os erros antes de transmitir: " + "; ".join(erros)
        return RedirectResponse(url=f"/nfe/{nfe_id}/previa", status_code=303)

    # dVenc nunca pode ser anterior a dhEmi (rejeição SEFAZ: "Data de vencimento
    # da parcela ... menor que Data de Emissao"). Valida ANTES de marcar como
    # enviada, para a nota continuar em rascunho e o usuário ajustar a data.
    erro_vencimento = _erro_vencimento_nfe(db, nfe)
    if erro_vencimento:
        request.session["error"] = erro_vencimento
        return RedirectResponse(url=f"/nfe/{nfe_id}/previa", status_code=303)

    itens_nfe = [{
        "produto_id": i.produto_id,
        "descricao": i.descricao,
        "ncm": i.ncm,
        "cfop": i.cfop,
        "unidade": i.unidade,
        "quantidade": i.quantidade,
        "preco_unitario": i.preco_unitario,
        "origem": getattr(db.query(Produto).filter(Produto.id == i.produto_id).first(), 'origem', 0) if i.produto_id else 0,
        "cst": i.cst,
        "csosn": i.csosn,
        "aliquota_icms": i.aliquota_icms,
        "aliquota_pis": i.aliquota_pis,
        "aliquota_cofins": i.aliquota_cofins,
        "cest": i.cest,
        "codigo_beneficio_fiscal": i.codigo_beneficio_fiscal,
        "desconto": i.desconto or 0,
    } for i in nfe.itens]

    # Marca como em processamento ANTES da chamada à API. O with_for_update()
    # acima serializa o duplo clique: a 2ª transação espera o commit e então
    # vê status="queued", sendo barrada pelo guarda.
    # Rejeitada: aloca o próximo número e limpa a invoice/chave da tentativa
    # recusada (que não consumiu numeração) antes de reenviar.
    if rejeitada:
        _preparar_nfe_rejeitada(db, empresa, nfe)
        db.flush()
    nfe.status = "queued"
    db.commit()

    try:
        # dhSaiEnt nunca pode ser anterior a dhEmi (Rejeicao 506). Persiste a
        # correcao para o XML, o DANFE e a previa usarem o mesmo horario.
        nfe.data_saida = _ajustar_data_saida(nfe.data_emissao, nfe.data_saida)
        data_emissao_str = nfe.data_emissao.strftime("%Y-%m-%dT%H:%M:%S") if nfe.data_emissao else None
        data_saida_str = nfe.data_saida.strftime("%Y-%m-%dT%H:%M:%S") if nfe.data_saida else None

        # Duplicatas: parcelas do contas a receber vinculadas DIRETAMENTE a
        # esta NFe (grupo <cobr>/<dup> do XML — obrigatório em vendas a prazo).
        # A cobrança deve vir da PRÓPRIA nota, nunca da consolidação de origem:
        # quando a consolidação é desmembrada em NFe + NFSe, cada documento tem
        # sua própria cobrança. Puxar a ContaReceber da consolidação (valor total)
        # embutiria o <cobr> da consolidação numa nota individual e, se a nota for
        # tratada como à vista, gera cStat 853.
        from models import StatusConta as _StatusConta
        _status_validos = ~ContaReceber.status.in_([_StatusConta.EXCLUIDO, _StatusConta.CANCELADO])
        contas_nfe = db.query(ContaReceber).filter(
            ContaReceber.nfe_id == nfe.id, _status_validos,
        ).order_by(ContaReceber.numero_parcela).all()
        if not contas_nfe and nfe.pedido_id:
            contas_nfe = db.query(ContaReceber).filter(
                ContaReceber.pedido_id == nfe.pedido_id, _status_validos,
            ).order_by(ContaReceber.numero_parcela).all()
        duplicatas = [
            {
                "numero": f"{c.numero_parcela or (idx + 1):03d}",
                "vencimento": c.data_vencimento.strftime("%Y-%m-%d") if c.data_vencimento else None,
                "valor": float(c.valor or 0),
            }
            for idx, c in enumerate(contas_nfe)
        ] if contas_nfe else None

        # Forma de pagamento: da NFe; fallback para a do pedido/consolidação
        forma_pag = forma_pagamento_str(getattr(nfe, 'forma_pagamento', None))
        if not forma_pag and nfe.pedido:
            forma_pag = forma_pagamento_str(nfe.pedido.forma_pagamento)
        if not forma_pag and contas_nfe:
            forma_pag = forma_pagamento_str(contas_nfe[0].forma_pagamento)

        # Recebimento a vista: NFe nao deve levar <cobr>/<dup> (cStat 853).
        # Mantem as duplicatas somente para formas diferidas (a prazo/boleto).
        from services.parcelamento import eh_pagamento_a_vista, eh_sem_pagamento
        if contas_nfe and eh_pagamento_a_vista(forma_pag):
            duplicatas = None
        # Sem pagamento (tPag 90): nao ha o que faturar. Mesmo que exista
        # cobranca antiga linkeda a nota, ela nao pode virar <cobr>/<dup> no XML.
        if eh_sem_pagamento(forma_pag):
            duplicatas = None

        # Sem ContaReceber ainda (caso padrao de NFe de pedido/consolidacao):
        # calcula as parcelas previstas para que o <cobr>/<dup> ja saia no XML.
        # As contas de verdade sao criadas so apos a autorizacao.
        if not duplicatas:
            duplicatas = _duplicatas_previstas_nfe(db, nfe, forma_pag)

        payload = montar_payload_nfe(
            empresa, cliente, itens_nfe,
            numero_nfe=nfe.numero,
            serie=nfe.serie or empresa.serie_nfe or 1,
            natureza_operacao=nfe.natureza_operacao,
            cfop=nfe.cfop,
            finalidade=nfe.finalidade if hasattr(nfe, 'finalidade') else "normal",
            indicador_presenca=nfe.indicador_presenca if hasattr(nfe, 'indicador_presenca') else 1,
            data_emissao=data_emissao_str,
            data_saida=data_saida_str,
            forma_pagamento=forma_pag,
            duplicatas=duplicatas,
            observacoes=getattr(nfe, 'observacoes', None),
            modalidade_frete=getattr(nfe, 'modalidade_frete', 9),
            frete_valor=getattr(nfe, 'valor_frete', 0) or 0,
            transportadora={
                "nome": nfe.transportadora.nome,
                "cpf_cnpj": nfe.transportadora.cpf_cnpj,
                "inscricao_estadual": nfe.transportadora.inscricao_estadual,
                "endereco": nfe.transportadora.endereco,
                "cidade": nfe.transportadora.cidade,
                "estado": nfe.transportadora.estado,
            } if getattr(nfe, 'transportadora', None) else None,
            crt=getattr(empresa, 'crt', None),
            suprimir_ibpt=bool(getattr(nfe, 'suprimir_ibpt', False)),
            nfe_referenciada=getattr(nfe, 'nfe_referenciada', None),
        )

        result = emitir_nfe(empresa, payload)
        invoice_id = result.get("invoiceId")

        nfe.invoice_id = invoice_id

        # Tenta capturar o motivo exato (cStat/xMotivo/protocolo) caso a
        # NotaAS/SEFAZ já devolva a rejeição de imediato. Não bloqueia a
        # emissão: se a consulta falhar ou ainda estiver processando, segue
        # como 'queued' e o webhook/Consultar Status atualiza depois.
        ja_emitida = False
        try:
            if invoice_id:
                status_data = consultar_status(empresa, invoice_id)
                cstat_val = status_data.get("cStat") or status_data.get("cstat")
                autorizado = cstat_val in (100, "100")
                erro_nfe = _extrair_erro_nfe(status_data)
                status_nf = status_data.get("status")

                if autorizado:
                    # cStat 100 = autorizado pela SEFAZ: sucesso, independentemente
                    # do status de ciclo informado pela NotaAs.
                    nfe.status = "issued"
                    nfe.protocolo = status_data.get("nProt") or nfe.protocolo
                    nfe.chave_acesso = status_data.get("chaveAcesso") or nfe.chave_acesso
                    nfe.mensagem_retorno = None
                    # Numero/serie/datas passam a vir da chave/XML autorizados
                    # ANTES de gerar cobranca (boleto usa o numero da SEFAZ).
                    _sincronizar_nfe_autorizada(db, empresa, nfe)
                    _garantir_cobranca_nfe(db, nfe)
                    # NF emitida => pedido FATURADO (amarra estado fiscal)
                    if nfe.pedido and nfe.pedido.status != StatusPedido.FATURADO:
                        nfe.pedido.status = StatusPedido.FATURADO
                    db.commit()
                    ja_emitida = True
                elif erro_nfe and (status_nf in (None, "error", "cancelled")
                                   or (cstat_val is not None and cstat_val not in (100, "100"))):
                    nfe.status = "error"
                    nfe.mensagem_retorno = erro_nfe
                    nfe.protocolo = status_data.get("nProt") or nfe.protocolo
                    db.commit()
                    request.session["error"] = f"Erro ao transmitir NFe #{nfe.numero}: {erro_nfe}"
                    return RedirectResponse(url=f"/nfe/{nfe.id}", status_code=303)
        except Exception as e:
            logger.warning(f"Falha ao consultar status imediato da NFe: {e}")

        if not ja_emitida:
            nfe.status = "queued"
        db.commit()

        # Baixa de estoque: venda de mercadoria (SAIDA_VENDA). Idempotente:
        # se o webhook issued chamar de novo, nao duplica.
        try:
            from services.estoque_service import baixar_nfe
            baixar_nfe(db, nfe)
        except Exception as e:
            logger.warning(f"Erro ao baixar estoque NFe: {e}")

        request.session["message"] = f"NFe #{nfe.numero} transmitida com sucesso!"

        # Boleto: somente apos a nota autorizada, usando o numero da NFe.
        # (idempotente: ignora contas cujo boleto ja foi emitido)
        if ja_emitida:
            try:
                from services.parcelamento import emitir_boleto_para_nota
                ok_b, erros_b = emitir_boleto_para_nota(db, nfe=nfe)
                msg_b = request.session.get("message") or ""
                if erros_b:
                    msg_b += f" | {ok_b} boleto(s) emitido(s), mas com erro(s): " + "; ".join(erros_b)
                elif ok_b:
                    msg_b += f" | {ok_b} boleto(s) emitido(s) com sucesso!"
                request.session["message"] = msg_b
                db.commit()
            except Exception as e:
                logger.exception("Erro ao emitir boleto apos autorizar NFe %s", nfe_id)
                request.session["message"] = (
                    (request.session.get("message") or "") + f" | erro ao emitir boleto: {e}"
                )

        return RedirectResponse(url=f"/nfe/{nfe.id}", status_code=303)
    except Exception as e:
        # Falhou a emissão: libera o rascunho para nova tentativa manual.
        try:
            nfe.status = "rascunho"
            nfe.invoice_id = None
            db.commit()
        except Exception:
            db.rollback()
        request.session["error"] = f"Erro ao transmitir NFe: {str(e)}"
        return RedirectResponse(url=f"/nfe/{nfe_id}/previa", status_code=303)


@router.get("/{nfe_id}")
def ver_nfe(request: Request, nfe_id: int, db: Session = Depends(get_db)):
    empresa = db.query(Empresa).first()
    nfe = db.query(NFe).options(
        joinedload(NFe.itens), joinedload(NFe.pedido), joinedload(NFe.os), joinedload(NFe.cliente)
    ).filter(NFe.id == nfe_id).first()
    if not nfe:
        request.session["error"] = "NFe não encontrada"
        return RedirectResponse(url="/nfe", status_code=303)

    if nfe.invoice_id and nfe.status in ("queued", "processing", "error"):
        try:
            status_data = consultar_status(empresa, nfe.invoice_id)
            cstat_val = status_data.get("cStat") or status_data.get("cstat")
            autorizado = cstat_val in (100, "100")
            novo_status = status_data.get("status")
            if autorizado:
                # cStat 100 = autorizado pela SEFAZ: sucesso, mesmo que a NotaAs
                # informe status 'error' num instante transitório.
                nfe.status = "issued"
                nfe.chave_acesso = status_data.get("chaveAcesso") or nfe.chave_acesso
                nfe.protocolo = status_data.get("nProt") or nfe.protocolo
                if not nfe.data_emissao:
                    nfe.data_emissao = _agora_local(empresa)
                nfe.mensagem_retorno = None
                _sincronizar_nfe_autorizada(db, empresa, nfe)
                _garantir_cobranca_nfe(db, nfe)
                # NF emitida => pedido FATURADO (amarra estado fiscal)
                if nfe.pedido and nfe.pedido.status != StatusPedido.FATURADO:
                    nfe.pedido.status = StatusPedido.FATURADO
                db.commit()
                # Boleto: somente apos a nota autorizada, usando o numero da NFe.
                try:
                    from services.parcelamento import emitir_boleto_para_nota
                    emitir_boleto_para_nota(db, nfe=nfe)
                    db.commit()
                except Exception as e:
                    logger.warning("Erro ao emitir boleto apos autorizar NFe %s: %s", nfe_id, e)
            elif novo_status and novo_status != nfe.status and not (nfe.status == "issued" and novo_status == "error"):
                nfe.status = novo_status
                nfe.chave_acesso = status_data.get("chaveAcesso") or nfe.chave_acesso
                nfe.protocolo = status_data.get("nProt") or nfe.protocolo
                if novo_status == "issued":
                    nfe.data_emissao = _agora_local(empresa)
                    nfe.mensagem_retorno = None
                    _salvar_xml_nfe(empresa, nfe, db)
                else:
                    erro = _extrair_erro_nfe(status_data)
                    if erro:
                        nfe.mensagem_retorno = erro
                db.commit()
        except Exception as e:
            logger.warning(f"Falha ao consultar status da NFe #{nfe_id}: {e}")
    from models import StatusConta as _StatusConta
    _status_ativos = ~ContaReceber.status.in_([_StatusConta.EXCLUIDO, _StatusConta.CANCELADO])
    # Cobranças vinculadas a esta NFe (por nfe_id), ao pedido de origem ou à
    # consolidação (cobrança agrupada NFe + NFSe). Exclui canceladas/excluídas.
    _filtros_cobranca = [ContaReceber.nfe_id == nfe.id]
    if nfe.pedido_id:
        _filtros_cobranca.append(ContaReceber.pedido_id == nfe.pedido_id)
    if nfe.consolidacao_id:
        _filtros_cobranca.append(ContaReceber.consolidacao_id == nfe.consolidacao_id)
    cobrancas = db.query(ContaReceber).filter(
        or_(*_filtros_cobranca), _status_ativos,
    ).order_by(ContaReceber.numero_parcela).all()
    cobranca = cobrancas[0] if cobrancas else None

    vencimento_sugerido = _vencimento_previsto_nfe(db, nfe)

    return request.app.state.templates.TemplateResponse(request, 
        "nfe/detalhe.html",
        {"request": request, "nfe": nfe, "empresa": empresa,
         "STATUS_LABELS": STATUS_LABELS,
         "FRETE_LABELS": FRETE_LABELS,
         "messages": _get_messages(request),
         "cobranca": cobranca,
         "cobrancas": cobrancas,
         "vencimento_sugerido": vencimento_sugerido,
         "cartas": nfe.cartas_correcao}
    )


@router.get("/{nfe_id}/pdf")
def baixar_pdf_nfe(request: Request, nfe_id: int, db: Session = Depends(get_db)):
    empresa = db.query(Empresa).first()
    nfe = db.query(NFe).filter(NFe.id == nfe_id).first()
    if not nfe or not (nfe.xml_text or nfe.invoice_id):
        raise HTTPException(status_code=404, detail="NFe não encontrada")

    def _local_xml_path():
        if nfe.xml_path and os.path.exists(f".{nfe.xml_path}"):
            return f".{nfe.xml_path}"
        busca = f"static/uploads/nfe/nfe_{nfe.numero}.xml"
        if os.path.exists(busca):
            return busca
        for fname in os.listdir("static/uploads/nfe"):
            if fname.endswith(".xml"):
                fpath = f"static/uploads/nfe/{fname}"
                try:
                    with open(fpath, 'r', encoding='utf-8') as f:
                        if nfe.invoice_id in f.read(500):
                            return fpath
                except Exception as e:
                    logger.warning(f"Erro ao ler XML NFe: {e}")
        return None

    def _gerar_danfe(xml_text):
        pdf_filename = f"danfe_{nfe.numero}.pdf"
        pdf_path = f"static/uploads/nfe/{pdf_filename}"
        os.makedirs("static/uploads/nfe", exist_ok=True)
        from services.nfe_danfe import gerar_danfe_pdf
        gerar_danfe_pdf(xml_text, pdf_path)
        nfe.pdf_path = f"/{pdf_path.replace(os.sep, '/')}"
        db.commit()
        return Response(content=open(pdf_path, 'rb').read(), media_type="application/pdf",
                        headers={"Content-Disposition": f"inline; filename={pdf_filename}"})

    # 0) Tenta XML persistido no banco (sobrevive a redeploys no Railway)
    if nfe.xml_text:
        try:
            return _gerar_danfe(nfe.xml_text)
        except Exception as e:
            logger.warning(f"Erro DANFE XML banco: {e}")

    # 1) Tenta XML local
    xml_path = _local_xml_path()
    if xml_path:
        try:
            with open(xml_path, 'r', encoding='utf-8') as f:
                xml_text = f.read()
                nfe.xml_text = xml_text
                db.commit()
                return _gerar_danfe(xml_text)
        except Exception as e:
            logger.warning(f"Erro DANFE XML local: {e}")

    # 2) Tenta baixar XML do NotaAs
    try:
        xml_text = baixar_xml(empresa, nfe.invoice_id)
        xml_path = f"static/uploads/nfe/nfe_{nfe.numero}.xml"
        os.makedirs("static/uploads/nfe", exist_ok=True)
        with open(xml_path, 'w', encoding='utf-8') as f:
            f.write(xml_text)
        nfe.xml_path = f"/{xml_path.replace(os.sep, '/')}"
        nfe.xml_text = xml_text
        db.commit()
        return _gerar_danfe(xml_text)
    except Exception as e:
        logger.warning(f"Erro DANFE NotaAs XML: {e}")

    # 3) Último fallback: PDF do NotaAs
    try:
        pdf_bytes = baixar_pdf(empresa, nfe.invoice_id)
        return Response(content=pdf_bytes, media_type="application/pdf",
                        headers={"Content-Disposition": f"inline; filename=nfe_{nfe.numero}.pdf"})
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Erro ao obter DANFE: {str(e)}")


@router.get("/{nfe_id}/xml")
def baixar_xml_nfe(request: Request, nfe_id: int, db: Session = Depends(get_db)):
    empresa = db.query(Empresa).first()
    nfe = db.query(NFe).filter(NFe.id == nfe_id).first()
    if not nfe or not (nfe.xml_text or nfe.invoice_id):
        raise HTTPException(status_code=404, detail="NFe não encontrada")
    if nfe.xml_text:
        return Response(content=nfe.xml_text, media_type="application/xml",
                        headers={"Content-Disposition": f"attachment; filename=nfe_{nfe.numero}.xml"})
    try:
        xml_text = baixar_xml(empresa, nfe.invoice_id)
        nfe.xml_text = xml_text
        db.commit()
        return Response(content=xml_text, media_type="application/xml",
                        headers={"Content-Disposition": f"attachment; filename=nfe_{nfe.numero}.xml"})
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/{nfe_id}/cancelar")
def cancelar_nfe_view(
    request: Request, nfe_id: int, db: Session = Depends(get_db),
    motivo: str = Form(...),
):
    empresa = db.query(Empresa).first()
    nfe = db.query(NFe).filter(NFe.id == nfe_id).first()
    if not nfe:
        request.session["error"] = "NFe não encontrada"
        return RedirectResponse(url="/nfe", status_code=303)
    if not nfe.invoice_id:
        request.session["error"] = "NFe sem invoiceId - não pode ser cancelada pela API"
        return RedirectResponse(url=f"/nfe/{nfe_id}", status_code=303)
    try:
        result = cancelar_nfe(empresa, nfe.invoice_id, motivo)
        nfe.status = "cancelled"
        nfe.mensagem_retorno = json.dumps(result)
        db.commit()
        request.session["message"] = "NFe cancelada com sucesso!"
    except Exception as e:
        request.session["error"] = f"Erro ao cancelar NFe: {str(e)}"
    return RedirectResponse(url=f"/nfe/{nfe_id}", status_code=303)


@router.get("/{nfe_id}/carta-correcao")
def carta_correcao_form(request: Request, nfe_id: int, db: Session = Depends(get_db)):
    """Exibe o formulário e o histórico de Cartas de Correção da NF-e."""
    empresa = db.query(Empresa).first()
    nfe = db.query(NFe).options(joinedload(NFe.cartas_correcao)).filter(NFe.id == nfe_id).first()
    if not nfe:
        request.session["error"] = "NFe não encontrada"
        return RedirectResponse(url="/nfe", status_code=303)
    if nfe.status != "issued":
        request.session["error"] = "Carta de Correção só é permitida em NF-e já autorizada (status issued)."
        return RedirectResponse(url=f"/nfe/{nfe_id}", status_code=303)
    if not nfe.invoice_id:
        request.session["error"] = "NF-e sem invoiceId (emitida via NotaAs) não suporta Carta de Correção pela API."
        return RedirectResponse(url=f"/nfe/{nfe_id}", status_code=303)
    cartas = db.query(NFeCartaCorrecao).filter(
        NFeCartaCorrecao.nfe_id == nfe_id
    ).order_by(NFeCartaCorrecao.sequencia).all()
    proxima_seq = (max((c.sequencia for c in cartas), default=0) + 1)
    return request.app.state.templates.TemplateResponse(request,
        "nfe/carta_correcao.html",
        {"request": request, "nfe": nfe, "empresa": empresa, "cartas": cartas,
         "proxima_seq": proxima_seq, "messages": _get_messages(request)}
    )


@router.post("/{nfe_id}/carta-correcao")
def carta_correcao_submit(
    request: Request, nfe_id: int, db: Session = Depends(get_db),
    correcao: str = Form(...),
):
    """Envia uma Carta de Correção Eletrônica (CC-e) para a SEFAZ via NotaAs."""
    empresa = db.query(Empresa).first()
    nfe = db.query(NFe).filter(NFe.id == nfe_id).first()
    if not nfe:
        request.session["error"] = "NFe não encontrada"
        return RedirectResponse(url="/nfe", status_code=303)
    if nfe.status != "issued":
        request.session["error"] = "Carta de Correção só é permitida em NF-e já autorizada."
        return RedirectResponse(url=f"/nfe/{nfe_id}", status_code=303)
    if not nfe.invoice_id:
        request.session["error"] = "NF-e sem invoiceId não suporta Carta de Correção pela API."
        return RedirectResponse(url=f"/nfe/{nfe_id}", status_code=303)
    if not correcao or len(correcao.strip()) < 15:
        request.session["error"] = "A correção deve ter no mínimo 15 caracteres."
        return RedirectResponse(url=f"/nfe/{nfe_id}/carta-correcao", status_code=303)
    if len(correcao) > 1000:
        request.session["error"] = "A correção deve ter no máximo 1000 caracteres."
        return RedirectResponse(url=f"/nfe/{nfe_id}/carta-correcao", status_code=303)

    ultima_seq = db.query(NFeCartaCorrecao).filter(
        NFeCartaCorrecao.nfe_id == nfe_id
    ).order_by(NFeCartaCorrecao.sequencia.desc()).first()
    sequencia = (ultima_seq.sequencia + 1) if ultima_seq else 1

    try:
        result = carta_correcao_nfe(empresa, nfe.invoice_id, correcao.strip())
        cc = NFeCartaCorrecao(
            nfe_id=nfe.id,
            sequencia=sequencia,
            correcao=correcao.strip(),
            status="issued",
            protocolo=result.get("protocolo") or result.get("nProt") or result.get("protocoloAutorizacao"),
            chave_acesso=nfe.chave_acesso,
            mensagem_retorno=json.dumps(result, ensure_ascii=False),
        )
        db.add(cc)
        db.commit()
        request.session["message"] = f"Carta de Correção #{sequencia} registrada com sucesso na SEFAZ!"
    except Exception as e:
        cc = NFeCartaCorrecao(
            nfe_id=nfe.id,
            sequencia=sequencia,
            correcao=correcao.strip(),
            status="error",
            chave_acesso=nfe.chave_acesso,
            mensagem_retorno=str(e),
        )
        db.add(cc)
        db.commit()
        request.session["error"] = f"Erro ao enviar Carta de Correção: {str(e)[:300]}"
    return RedirectResponse(url=f"/nfe/{nfe_id}/carta-correcao", status_code=303)


@router.get("/invoices/{invoice_id}/status")
def poll_status(
    request: Request, invoice_id: str, db: Session = Depends(get_db),
    redirect: bool = Query(False),
):
    empresa = db.query(Empresa).first()
    if not empresa:
        return JSONResponse({"error": "Empresa não configurada"}, status_code=400)
    try:
        data = consultar_status(empresa, invoice_id)
        nfe = db.query(NFe).filter(NFe.invoice_id == invoice_id).first()
        if nfe:
            cstat_val = data.get("cStat") or data.get("cstat")
            autorizado = cstat_val in (100, "100")
            novo_status = data.get("status")

            if autorizado:
                # cStat 100 = autorizado pela SEFAZ: sucesso, independentemente
                # do status de ciclo informado pela NotaAs (que pode vir como
                # 'error' num instante em que a SEFAZ já autorizou).
                nfe.status = "issued"
                nfe.chave_acesso = data.get("chaveAcesso") or nfe.chave_acesso
                nfe.protocolo = data.get("nProt") or nfe.protocolo
                if not nfe.data_emissao:
                    nfe.data_emissao = _agora_local(empresa)
                nfe.mensagem_retorno = None
                _sincronizar_nfe_autorizada(db, empresa, nfe)
            elif novo_status and novo_status != nfe.status:
                # Não retrocede uma NFe já autorizada para 'error' por uma
                # resposta transitória da NotaAs.
                if not (nfe.status == "issued" and novo_status == "error"):
                    nfe.status = novo_status
                    nfe.chave_acesso = data.get("chaveAcesso") or nfe.chave_acesso
                    nfe.protocolo = data.get("nProt") or nfe.protocolo
                    if novo_status == "issued":
                        if not nfe.data_emissao:
                            nfe.data_emissao = _agora_local(empresa)
                        nfe.mensagem_retorno = None
                        _sincronizar_nfe_autorizada(db, empresa, nfe)
                    else:
                        erro = _extrair_erro_nfe(data)
                        if erro:
                            nfe.mensagem_retorno = erro
            db.commit()
        if redirect and nfe:
            request.session["message"] = f"Status atualizado: {STATUS_LABELS.get(nfe.status, nfe.status)}"
            return RedirectResponse(url=f"/nfe/{nfe.id}", status_code=303)
        return JSONResponse(data)
    except Exception as e:
        if redirect and nfe:
            request.session["error"] = f"Erro ao consultar status: {str(e)}"
            return RedirectResponse(url=f"/nfe/{nfe.id}", status_code=303)
        return JSONResponse({"error": str(e)}, status_code=500)


@router.get("/{nfe_id}/sincronizar")
def sincronizar_status_nfe(request: Request, nfe_id: int, db: Session = Depends(get_db)):
    """Sincroniza o status de uma NFe importada.

    - Se houver invoice_id (NotaAs), consulta a NotaAs.
    - Caso contrário (origem importada sem invoice_id), confere a SEFAZ pela
      chave de acesso: se a SEFAZ retornar o evento de cancelamento, marca a
      NFe como cancelada localmente. Assim, quem cancela a NFe direto no portal
      da NotaAs/SEFAZ consegue apenas atualizar o status aqui.
    """
    empresa = db.query(Empresa).first()
    nfe = db.query(NFe).filter(NFe.id == nfe_id).first()
    if not nfe:
        request.session["error"] = "NFe não encontrada"
        return RedirectResponse(url="/nfe", status_code=303)
    try:
        if nfe.invoice_id:
            data = consultar_status(empresa, nfe.invoice_id)
            cstat_val = data.get("cStat") or data.get("cstat")
            if cstat_val in (100, "100"):
                nfe.status = "issued"
                nfe.chave_acesso = data.get("chaveAcesso") or nfe.chave_acesso
                nfe.protocolo = data.get("nProt") or nfe.protocolo
                if not nfe.data_emissao:
                    nfe.data_emissao = _agora_local(empresa)
                nfe.mensagem_retorno = None
                _sincronizar_nfe_autorizada(db, empresa, nfe)
            else:
                novo = data.get("status")
                if novo:
                    nfe.status = novo
            db.commit()
            request.session["message"] = f"Status atualizado: {STATUS_LABELS.get(nfe.status, nfe.status)}"
        elif nfe.chave_acesso:
            from services.nfe_distribuicao import NFeDistribuicaoService, NFeDistribuicaoError
            service = NFeDistribuicaoService(empresa, db=db)
            try:
                resultado = service.consultar_por_chave(empresa.cnpj, nfe.chave_acesso)
                schema = resultado.get("schema", "") or ""
                xml = resultado.get("xml", "") or ""
                cancelada = ("Evento" in schema) or ("procEvento" in xml) or ("110111" in xml)
                if cancelada:
                    nfe.status = "cancelled"
                    nfe.mensagem_retorno = "Cancelada (conferido via SEFAZ)"
                    db.commit()
                    request.session["message"] = "NFe marcada como CANCELADA (conferida na SEFAZ)."
                else:
                    request.session["message"] = "NFe continua ATIVA na SEFAZ (status mantido como Autorizada)."
            except NFeDistribuicaoError as e:
                msg = str(e)
                # cStat 652/653: NF-e já cancelada na SEFAZ (arquivo indisponível
                # para download). A própria rejeição confirma o cancelamento.
                if "Cancelada" in msg or "652" in msg or "653" in msg:
                    nfe.status = "cancelled"
                    nfe.mensagem_retorno = "Cancelada (conferido via SEFAZ)"
                    db.commit()
                    request.session["message"] = "NFe marcada como CANCELADA (conferida na SEFAZ)."
                else:
                    raise
        else:
            request.session["error"] = "NFe sem chave de acesso nem invoiceId para sincronizar."
    except Exception as e:
        request.session["error"] = f"Erro ao sincronizar status: {str(e)}"
    return RedirectResponse(url=f"/nfe/{nfe_id}", status_code=303)


@router.get("/municipios")
def buscar_municipios(
    request: Request, db: Session = Depends(get_db),
    uf: str = Query(""),
):
    empresa = db.query(Empresa).first()
    if not empresa or not empresa.notaas_api_key:
        return JSONResponse({"error": "API Key NotaAs não configurada"}, status_code=400)
    try:
        data = consultar_municipios(empresa, uf or None)
        return JSONResponse(data)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@router.get("/produtos/buscar")
def buscar_produtos_nfe(
    request: Request, db: Session = Depends(get_db),
    q: str = Query(""),
):
    if not q or len(q) < 2:
        return JSONResponse({"results": []})
    from sqlalchemy import or_
    results = db.query(Produto).filter(
        Produto.tipo == "produto",
        Produto.situacao == "A",
        or_(
            Produto.nome.ilike(f"%{q}%"),
            Produto.codigo.ilike(f"%{q}%"),
        )
    ).order_by(Produto.nome).limit(20).all()
    return JSONResponse({"results": [{
        "id": p.id, "nome": p.nome, "ncm": p.ncm or "99999999",
        "unidade": p.unidade or "UN", "preco": float(p.preco or 0),
        "estoque": p.estoque or 0, "codigo": p.codigo or "",
    } for p in results]})


@router.post("/webhook")
async def webhook_nfe(request: Request, db: Session = Depends(get_db)):
    webhook_secret = os.environ.get("WEBHOOK_NFE_SECRET", "")
    if not webhook_secret:
        logger.warning("WEBHOOK_NFE_SECRET não configurado - webhook bloqueado")
        return JSONResponse({"status": "error", "message": "Forbidden"}, status_code=403)
    provided = request.headers.get("X-Webhook-Secret") or request.query_params.get("secret") or ""
    if not secrets.compare_digest(provided, webhook_secret):
        return JSONResponse({"status": "error", "message": "Forbidden"}, status_code=403)
    try:
        body = await request.json()
        event = body.get("event", "")
        data = body.get("data", {})
        invoice_id = data.get("invoiceId") or body.get("invoiceId")
        
        if not invoice_id:
            return JSONResponse({"status": "ignored"})

        nfe = db.query(NFe).filter(NFe.invoice_id == invoice_id).first()
        if not nfe:
            return JSONResponse({"status": "not_found"})

        if event in ("nfe.issued", "nfce.issued"):
            nfe.status = "issued"
            nfe.chave_acesso = data.get("chaveAcesso") or nfe.chave_acesso
            nfe.protocolo = data.get("nProt") or nfe.protocolo
            empresa = db.query(Empresa).first()
            if not nfe.data_emissao:
                nfe.data_emissao = _agora_local(empresa)
            if empresa:
                _sincronizar_nfe_autorizada(db, empresa, nfe)
            # Boleto: somente apos a nota autorizada, usando o numero da NFe.
            try:
                from services.parcelamento import emitir_boleto_para_nota
                emitir_boleto_para_nota(db, nfe=nfe)
            except Exception as e:
                logger.warning("Erro ao emitir boleto apos autorizar NFe %s: %s", nfe_id, e)
            # Dispara e-mail pos-autorizacao para o cliente da NFe (DANFE pronto)
            try:
                from services.email_service import enviar_documentos_cliente
                if empresa and getattr(empresa, "email_auto_enviar", False) and nfe.cliente:
                    enviar_documentos_cliente(db, nfe.cliente, nfes=[nfe], incluir_xml=False)
            except Exception as e:
                logger.warning(f"Erro ao disparar e-mail pos-autorizacao NFe: {e}")
            # Baixa de estoque: venda de mercadoria (SAIDA_VENDA)
            try:
                from services.estoque_service import baixar_nfe
                baixar_nfe(db, nfe)
            except Exception as e:
                logger.warning(f"Erro ao baixar estoque NFe: {e}")
        elif event in ("nfe.error", "nfce.error"):
            nfe.status = "error"
            nfe.mensagem_retorno = _extrair_erro_nfe(data) or json.dumps(data, ensure_ascii=False)
        elif event in ("nfe.cancelled", "nfce.cancelled"):
            nfe.status = "cancelled"
            nfe.mensagem_retorno = json.dumps(data)
        
        db.commit()
        return JSONResponse({"status": "updated", "invoice_id": invoice_id})
    except Exception as e:
        return JSONResponse({"status": "error", "message": str(e)}, status_code=500)


