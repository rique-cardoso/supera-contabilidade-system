"""
Orquestrador da sincronização de clientes: planilha do Domínio -> banco / Nibo / Asaas.

Uso:
    from services.sync_orchestrator import sync_clientes

    relatorio = sync_clientes("clientes.xlsx")                       # dry_run (padrão)
    relatorio = sync_clientes(arquivo, sync_asaas=False, dry_run=False)
    print(relatorio.summary)

Fluxo por execução:
  1. Parseia a planilha (services.dominio_parser).
  2. Carrega uma única vez os mapas completos de clientes do Nibo e do Asaas
     (apenas dos destinos habilitados).
  3. Indexa uma única vez a base Supera por dígitos do documento
     (Cliente.cpf e Empresa.cnpj, que o cadastro manual grava com máscara).
  4. Para cada cliente único (por documento):
     - Supera:
         CPF  (11) -> Cliente (nome_responsavel, cpf mascarado, telefone, email)
         CNPJ (14) -> Empresa (nome_empresa, cnpj mascarado, cnae="", cliente=None)
                      + EnderecoEmpresa quando a planilha traz logradouro/CEP
         OUTRO     -> ignorado com aviso
       Existente: não duplica, só completa campos vazios. Se o documento já existe
       no Nibo/Asaas, grava nibo_id/asaas_id no Cliente (CPF) ou na Empresa (CNPJ).
     - Nibo: existe ativo -> ignora; existe inativo -> ignora + aviso;
       não existe -> cria e salva nibo_id.
     - Asaas: existe -> ignora e salva asaas_id; doc fora de 11/14 dígitos -> ignora + aviso;
       senão -> cria e salva asaas_id.

Trava de lotes grandes (max_external_creates):
  Depois de carregar os mapas e antes de gravar qualquer coisa, conta quantos
  clientes novos seriam criados no Nibo e no Asaas (sem contar existentes,
  inativos no Nibo e documentos que não são CPF/CNPJ). Se algum destino passar
  do limite: em dry_run o relatório sai normal com limite_excedido=True e uma
  mensagem de alerta; em execução real nada é gravado (bloqueado=True).
  O padrão None (usado pelo comando sync_clientes) não limita.

Erros de um cliente (validação ou API) são registrados no relatório e não
interrompem o processamento dos demais.
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import asdict, dataclass, field
from typing import Any, BinaryIO

from django.db import DatabaseError, IntegrityError, transaction

from clientes.models import Cliente, Empresa, EnderecoEmpresa
from services.asaas_client import AsaasClient, AsaasError
from services.dominio_parser import parse_dominio_file
from services.nibo_client import NiboClient, NiboError

logger = logging.getLogger(__name__)

# Ações registradas por destino
CRIADO = "criado"
CRIARIA = "criaria"            # dry_run
EXISTENTE = "existente"
IGNORADO = "ignorado"
ERRO = "erro"
DESATIVADO = "desativado"      # destino não habilitado nesta execução

_NON_DIGITS = re.compile(r"\D+")


def _only_digits(value: Any) -> str:
    return _NON_DIGITS.sub("", str(value or ""))


def _doc_type(doc: str) -> str:
    return {11: "CPF", 14: "CNPJ"}.get(len(doc), "OUTRO")


def format_cpf(doc: str) -> str:
    """'12345678909' -> '123.456.789-09' (mesmo formato do cadastro manual)."""
    return f"{doc[:3]}.{doc[3:6]}.{doc[6:9]}-{doc[9:]}"


def format_cnpj(doc: str) -> str:
    """'11222333000181' -> '11.222.333/0001-81' (mesmo formato do cadastro manual)."""
    return f"{doc[:2]}.{doc[2:5]}.{doc[5:8]}/{doc[8:12]}-{doc[12:]}"


def format_cep(value: Any) -> str:
    cep = _only_digits(value)
    return f"{cep[:5]}-{cep[5:]}" if len(cep) == 8 else cep


def _fit(value: Any, model, field_name: str) -> str:
    """Converte para str e corta no max_length do campo do model."""
    text = str(value or "").strip()
    return text[: model._meta.get_field(field_name).max_length]


def _has_endereco(empresa: Empresa) -> bool:
    try:
        return empresa.endereco is not None
    except EnderecoEmpresa.DoesNotExist:
        return False


@dataclass
class ClienteResult:
    code: str
    doc: str
    doc_type: str
    name: str
    db_model: str = ""             # "cliente" (CPF) ou "empresa" (CNPJ) na base Supera
    db_id: int | None = None
    db: str = DESATIVADO
    nibo: str = DESATIVADO
    asaas: str = DESATIVADO
    nibo_id: str | None = None
    asaas_id: str | None = None
    messages: list[str] = field(default_factory=list)


@dataclass
class SyncReport:
    dry_run: bool
    sync_db: bool
    sync_nibo: bool
    sync_asaas: bool
    total_registros: int = 0
    clientes: list[ClienteResult] = field(default_factory=list)
    avisos_parser: list[str] = field(default_factory=list)
    avisos: list[str] = field(default_factory=list)
    erros: list[str] = field(default_factory=list)
    # Trava de lotes grandes (ver max_external_creates no SyncOrchestrator)
    max_external_creates: int | None = None
    novos_nibo: int = 0
    novos_asaas: int = 0
    limite_excedido: bool = False
    bloqueado: bool = False
    limite_mensagem: str = ""

    def count(self, destino: str, acao: str) -> int:
        return sum(1 for c in self.clientes if getattr(c, destino) == acao)

    @property
    def summary(self) -> dict[str, dict[str, int]]:
        acoes = (CRIADO, CRIARIA, EXISTENTE, IGNORADO, ERRO)
        return {
            destino: {acao: self.count(destino, acao) for acao in acoes}
            for destino, ativo in (("db", self.sync_db), ("nibo", self.sync_nibo), ("asaas", self.sync_asaas))
            if ativo
        }

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["summary"] = self.summary
        return data


class SyncOrchestrator:
    def __init__(
        self,
        sync_db: bool = True,
        sync_nibo: bool = True,
        sync_asaas: bool = True,
        dry_run: bool = True,
        nibo_client: NiboClient | None = None,
        asaas_client: AsaasClient | None = None,
        max_external_creates: int | None = None,
    ):
        self.sync_db = sync_db
        self.sync_nibo = sync_nibo
        self.sync_asaas = sync_asaas
        self.dry_run = dry_run
        self.max_external_creates = max_external_creates
        self.nibo = nibo_client or (NiboClient() if sync_nibo else None)
        self.asaas = asaas_client or (AsaasClient() if sync_asaas else None)
        self.nibo_map: dict[str, dict] = {}
        self.asaas_map: dict[str, dict] = {}
        self.clientes_por_doc: dict[str, Cliente] = {}
        self.empresas_por_doc: dict[str, Empresa] = {}
        self._empresas_incompletas = 0
        self.report = SyncReport(dry_run=dry_run, sync_db=sync_db, sync_nibo=sync_nibo, sync_asaas=sync_asaas)
        self.report.max_external_creates = max_external_creates

    # ------------------------------------------------------------------
    # Execução
    # ------------------------------------------------------------------

    def run(self, source: str | os.PathLike | BinaryIO | bytes, filename: str | None = None) -> SyncReport:
        # (1) Planilha. ValueError/ImportError de formato sobem para quem chamou.
        registros, avisos_parser = parse_dominio_file(source, filename=filename)
        self.report.total_registros = len(registros)
        self.report.avisos_parser = avisos_parser

        # (2) Mapas completos das APIs, uma única vez. Falha aqui aborta a execução:
        # sem o mapa não há como saber o que já existe e haveria risco de duplicar.
        if self.sync_nibo:
            self.nibo_map = self.nibo.fetch_all_customers()
            logger.info("Nibo: %d clientes carregados", len(self.nibo_map))
        if self.sync_asaas:
            self.asaas_map = self.asaas.fetch_all_customers()
            logger.info("Asaas: %d clientes carregados", len(self.asaas_map))

        # Trava de lotes grandes: decidida antes de qualquer gravação em qualquer destino.
        if self._check_external_limit(registros):
            return self.report

        if self.sync_db:
            self._load_supera_index()

        # (3..5) Cliente a cliente.
        for record in registros:
            if not record.get("doc"):
                self._warn(f"Código {record.get('code')} ({record.get('name') or 'sem nome'}): "
                           "sem documento, ignorado em todos os destinos")
                continue
            self._process(record)

        if self._empresas_incompletas:
            self._warn(f"{self._empresas_incompletas} empresa(s) criada(s) na base Supera sem responsável "
                       "(Cliente) e sem CNAE: a planilha do Domínio não traz esses dados")
        return self.report

    def _check_external_limit(self, registros: list[dict]) -> bool:
        """
        Conta os clientes novos no Nibo/Asaas e aplica max_external_creates.

        Retorna True quando a execução deve ser interrompida (limite excedido fora do dry_run).
        """
        docs = {r["doc"] for r in registros if r.get("doc") and _doc_type(r["doc"]) != "OUTRO"}
        if self.sync_nibo:
            # Presente no mapa = já existe (ativo ou inativo): não conta.
            self.report.novos_nibo = sum(1 for d in docs if d not in self.nibo_map)
        if self.sync_asaas:
            self.report.novos_asaas = sum(1 for d in docs if d not in self.asaas_map)

        limite = self.max_external_creates
        if limite is None or max(self.report.novos_nibo, self.report.novos_asaas) <= limite:
            return False

        self.report.limite_excedido = True
        excesso = (f"{self.report.novos_nibo} cadastro(s) novo(s) no Nibo e {self.report.novos_asaas} "
                   f"no Asaas, acima do limite de {limite} cadastros novos por destino na interface web")
        if self.dry_run:
            self.report.limite_mensagem = (
                f"Esta planilha geraria {excesso}. A execução real pela web será bloqueada: "
                "ela deve ser executada via linha de comando no servidor (comando sync_clientes)."
            )
            logger.warning(self.report.limite_mensagem)
            return False

        self.report.bloqueado = True
        self.report.limite_mensagem = (
            f"Sincronização bloqueada: esta planilha geraria {excesso}. Nada foi gravado na base "
            "Supera, no Nibo nem no Asaas. Para lotes grandes, solicite ao suporte a execução "
            "via linha de comando no servidor (comando sync_clientes)."
        )
        logger.warning(self.report.limite_mensagem)
        return True

    def _process(self, record: dict) -> None:
        result = ClienteResult(
            code=record.get("code") or "",
            doc=record["doc"],
            doc_type=record.get("doc_type") or "",
            name=record.get("name") or "",
        )
        self.report.clientes.append(result)

        obj = self._step_db(record, result)
        self._step_nibo(record, result, obj)
        self._step_asaas(record, result, obj)

    # ------------------------------------------------------------------
    # (3) Base Supera: CPF -> Cliente | CNPJ -> Empresa (+ EnderecoEmpresa)
    # ------------------------------------------------------------------

    def _load_supera_index(self) -> None:
        """
        Indexa Cliente.cpf e Empresa.cnpj pelos dígitos, uma única vez.

        O cadastro manual grava os documentos com máscara ('123.456.789-09',
        '11.222.333/0001-81'); comparar só dígitos evita duplicar esses registros.
        """
        self.clientes_por_doc = {}
        for cliente in Cliente.objects.all():
            doc = _only_digits(cliente.cpf)
            if doc:
                self.clientes_por_doc.setdefault(doc, cliente)
        self.empresas_por_doc = {}
        for empresa in Empresa.objects.select_related("endereco"):
            doc = _only_digits(empresa.cnpj)
            if doc:
                self.empresas_por_doc.setdefault(doc, empresa)

    def _step_db(self, record: dict, result: ClienteResult) -> Cliente | Empresa | None:
        if not self.sync_db:
            return None

        doc_type = _doc_type(record["doc"])
        try:
            if doc_type == "CPF":
                result.db_model = "cliente"
                obj = self._sync_cliente(record, result)
            elif doc_type == "CNPJ":
                result.db_model = "empresa"
                obj = self._sync_empresa(record, result)
            else:
                result.db = IGNORADO
                self._warn(f"{self._label(result)}: documento com {len(record['doc'])} dígitos não é "
                           "CPF nem CNPJ, ignorado na base Supera", result)
                return None
        except (IntegrityError, DatabaseError) as exc:
            result.db = ERRO
            self._error(f"{self._label(result)}: erro na base Supera ({exc})", result)
            return None

        if obj is not None and obj.pk:
            result.db_id = obj.pk

        # Vincula IDs que já existem nas APIs (inclusive Nibo inativo).
        nibo_existing = self.nibo_map.get(record["doc"])
        if nibo_existing and nibo_existing.get("id"):
            self._attach(obj, "nibo_id", nibo_existing["id"], result)
        asaas_existing = self.asaas_map.get(record["doc"])
        if asaas_existing and asaas_existing.get("id"):
            self._attach(obj, "asaas_id", asaas_existing["id"], result)
        return obj

    def _sync_cliente(self, record: dict, result: ClienteResult) -> Cliente | None:
        doc = record["doc"]
        values = {
            "nome_responsavel": _fit(record.get("name"), Cliente, "nome_responsavel"),
            "telefone": _fit(record.get("phone"), Cliente, "telefone"),
            "email": _fit(record.get("email"), Cliente, "email"),
        }
        cliente = self.clientes_por_doc.get(doc)
        if cliente is not None:
            result.db = EXISTENTE
            self._fill_blanks(cliente, values, result)
            return cliente

        if self.dry_run:
            result.db = CRIARIA
            return None

        with transaction.atomic():
            cliente = Cliente.objects.create(cpf=format_cpf(doc), **values)
        self.clientes_por_doc[doc] = cliente
        result.db = CRIADO
        return cliente

    def _sync_empresa(self, record: dict, result: ClienteResult) -> Empresa | None:
        doc = record["doc"]
        endereco_values = self._endereco_values(record)
        empresa = self.empresas_por_doc.get(doc)

        if empresa is not None:
            result.db = EXISTENTE
            self._fill_blanks(empresa, {"nome_empresa": _fit(record.get("name"), Empresa, "nome_empresa")}, result)
            if endereco_values and not _has_endereco(empresa):
                if self.dry_run:
                    result.messages.append("criaria endereço da empresa")
                else:
                    empresa.endereco = EnderecoEmpresa.objects.create(empresa=empresa, **endereco_values)
                    result.messages.append("endereço da empresa criado")
            return empresa

        if self.dry_run:
            result.db = CRIARIA
            return None

        with transaction.atomic():
            empresa = Empresa.objects.create(
                cliente=None,  # a planilha do Domínio não traz o responsável (CPF)
                nome_empresa=_fit(record.get("name"), Empresa, "nome_empresa"),
                cnpj=format_cnpj(doc),
                cnae="",  # a planilha do Domínio não traz o CNAE
            )
            if endereco_values:
                empresa.endereco = EnderecoEmpresa.objects.create(empresa=empresa, **endereco_values)
        self.empresas_por_doc[doc] = empresa
        self._empresas_incompletas += 1
        result.db = CRIADO
        result.messages.append("empresa criada sem responsável e sem CNAE: completar no cadastro")
        return empresa

    @staticmethod
    def _endereco_values(record: dict) -> dict | None:
        """Campos de EnderecoEmpresa; None quando a planilha não traz endereço."""
        if not (record.get("street") or record.get("cep")):
            return None
        return {
            "logradouro": _fit(record.get("street"), EnderecoEmpresa, "logradouro"),
            "numero": _fit(record.get("number") or "S/N", EnderecoEmpresa, "numero"),
            "complemento": _fit(record.get("complement"), EnderecoEmpresa, "complemento") or None,
            "bairro": _fit(record.get("district"), EnderecoEmpresa, "bairro"),
            "cidade": _fit(record.get("city"), EnderecoEmpresa, "cidade"),
            "estado": _fit(record.get("state"), EnderecoEmpresa, "estado").upper(),
            "cep": _fit(format_cep(record.get("cep")), EnderecoEmpresa, "cep"),
        }

    def _fill_blanks(self, obj: Cliente | Empresa, values: dict, result: ClienteResult) -> None:
        """Preenche apenas campos vazios de um registro existente; nunca sobrescreve dados."""
        changed = [f for f, v in values.items() if v and not getattr(obj, f)]
        if not changed:
            return
        if self.dry_run:
            result.messages.append(f"completaria {', '.join(changed)}")
            return
        for f in changed:
            setattr(obj, f, values[f])
        obj.save(update_fields=changed)
        result.messages.append(f"completado {', '.join(changed)}")

    def _attach(self, obj: Cliente | Empresa | None, field_name: str, value: Any, result: ClienteResult) -> None:
        """Registra o ID externo no resultado e, fora do dry_run, grava no Cliente/Empresa."""
        value = str(value)
        setattr(result, field_name, value)
        if obj is None:
            return
        current = getattr(obj, field_name)
        if current == value:
            return
        if current:
            self._warn(f"{self._label(result)}: {field_name} '{current}' substituído por '{value}'", result)
        if self.dry_run:
            result.messages.append(f"atualizaria {field_name}={value}")
            return
        setattr(obj, field_name, value)
        obj.save(update_fields=[field_name])
        result.messages.append(f"{field_name}={value} salvo em {obj._meta.model_name}")

    # ------------------------------------------------------------------
    # (4) Nibo
    # ------------------------------------------------------------------

    def _step_nibo(self, record: dict, result: ClienteResult, obj: Cliente | Empresa | None) -> None:
        if not self.sync_nibo:
            return

        existing = self.nibo_map.get(record["doc"])
        if existing:
            result.nibo_id = str(existing.get("id") or "") or None
            if existing.get("is_inactive"):
                result.nibo = IGNORADO
                self._warn(f"{self._label(result)}: cliente inativo no Nibo (id {result.nibo_id}), "
                           "não reativado", result)
            else:
                result.nibo = EXISTENTE
            return

        try:
            response = self.nibo.create_customer(record, dry_run=self.dry_run)
        except (ValueError, NiboError) as exc:
            result.nibo = ERRO
            self._error(f"{self._label(result)}: Nibo: {exc}", result)
            return

        if self.dry_run:
            result.nibo = CRIARIA
            return

        result.nibo = CRIADO
        nibo_id = response.get("id")
        self.nibo_map[record["doc"]] = {"id": nibo_id, "name": record.get("name"), "is_inactive": False}
        if nibo_id:
            self._attach(obj, "nibo_id", nibo_id, result)
        else:
            self._warn(f"{self._label(result)}: Nibo não retornou o id do cliente criado", result)

    # ------------------------------------------------------------------
    # (5) Asaas
    # ------------------------------------------------------------------

    def _step_asaas(self, record: dict, result: ClienteResult, obj: Cliente | Empresa | None) -> None:
        if not self.sync_asaas:
            return

        existing = self.asaas_map.get(record["doc"])
        if existing:
            # asaas_id já foi vinculado ao Cliente/Empresa na etapa da base Supera.
            result.asaas = EXISTENTE
            result.asaas_id = str(existing.get("id") or "") or None
            return

        if _doc_type(record["doc"]) == "OUTRO":
            result.asaas = IGNORADO
            self._warn(f"{self._label(result)}: documento '{record['doc']}' não é CPF/CNPJ, "
                       "não enviado ao Asaas", result)
            return

        try:
            response = self.asaas.create_customer(record, dry_run=self.dry_run)
        except (ValueError, AsaasError) as exc:
            result.asaas = ERRO
            self._error(f"{self._label(result)}: Asaas: {exc}", result)
            return

        if self.dry_run:
            result.asaas = CRIARIA
            return

        result.asaas = CRIADO
        self.asaas_map[record["doc"]] = response
        if response.get("id"):
            self._attach(obj, "asaas_id", response["id"], result)
        else:
            self._warn(f"{self._label(result)}: Asaas não retornou o id do cliente criado", result)

    # ------------------------------------------------------------------
    # Relatório
    # ------------------------------------------------------------------

    @staticmethod
    def _label(result: ClienteResult) -> str:
        return f"Código {result.code} / doc {result.doc} ({result.name or 'sem nome'})"

    def _warn(self, message: str, result: ClienteResult | None = None) -> None:
        self.report.avisos.append(message)
        if result is not None:
            result.messages.append(f"aviso: {message}")
        logger.info(message)

    def _error(self, message: str, result: ClienteResult | None = None) -> None:
        self.report.erros.append(message)
        if result is not None:
            result.messages.append(f"erro: {message}")
        logger.warning(message)


def sync_clientes(
    source: str | os.PathLike | BinaryIO | bytes,
    sync_db: bool = True,
    sync_nibo: bool = True,
    sync_asaas: bool = True,
    dry_run: bool = True,
    filename: str | None = None,
) -> SyncReport:
    """Atalho: instancia o SyncOrchestrator e executa a sincronização do arquivo."""
    orchestrator = SyncOrchestrator(
        sync_db=sync_db, sync_nibo=sync_nibo, sync_asaas=sync_asaas, dry_run=dry_run,
    )
    return orchestrator.run(source, filename=filename)
