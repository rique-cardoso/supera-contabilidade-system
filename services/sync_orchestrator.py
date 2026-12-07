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
  3. Para cada cliente único (por documento):
     - Banco: get_or_create de Cliente pelo documento (em dry_run só consulta).
       Se o documento já existe no Nibo/Asaas, vincula nibo_id/asaas_id.
     - Nibo: existe ativo -> ignora; existe inativo -> ignora + aviso;
       não existe -> cria e salva nibo_id.
     - Asaas: existe -> ignora e salva asaas_id; doc_type OUTRO -> ignora + aviso;
       senão -> cria e salva asaas_id.

Erros de um cliente (validação ou API) são registrados no relatório e não
interrompem o processamento dos demais.
"""

from __future__ import annotations

import logging
import os
from dataclasses import asdict, dataclass, field
from typing import Any, BinaryIO

from django.db import IntegrityError

from clientes.models import Cliente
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

_CPF_MAX_LENGTH = Cliente._meta.get_field("cpf").max_length
_NOME_MAX_LENGTH = Cliente._meta.get_field("nome_responsavel").max_length
_TELEFONE_MAX_LENGTH = Cliente._meta.get_field("telefone").max_length


@dataclass
class ClienteResult:
    code: str
    doc: str
    doc_type: str
    name: str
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
    ):
        self.sync_db = sync_db
        self.sync_nibo = sync_nibo
        self.sync_asaas = sync_asaas
        self.dry_run = dry_run
        self.nibo = nibo_client or (NiboClient() if sync_nibo else None)
        self.asaas = asaas_client or (AsaasClient() if sync_asaas else None)
        self.nibo_map: dict[str, dict] = {}
        self.asaas_map: dict[str, dict] = {}
        self.report = SyncReport(dry_run=dry_run, sync_db=sync_db, sync_nibo=sync_nibo, sync_asaas=sync_asaas)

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

        # (3..5) Cliente a cliente.
        for record in registros:
            if not record.get("doc"):
                self._warn(f"Código {record.get('code')} ({record.get('name') or 'sem nome'}): "
                           "sem documento, ignorado em todos os destinos")
                continue
            self._process(record)

        return self.report

    def _process(self, record: dict) -> None:
        result = ClienteResult(
            code=record.get("code") or "",
            doc=record["doc"],
            doc_type=record.get("doc_type") or "",
            name=record.get("name") or "",
        )
        self.report.clientes.append(result)

        cliente = self._step_db(record, result)
        self._step_nibo(record, result, cliente)
        self._step_asaas(record, result, cliente)

    # ------------------------------------------------------------------
    # (3) Banco
    # ------------------------------------------------------------------

    def _step_db(self, record: dict, result: ClienteResult) -> Cliente | None:
        if not self.sync_db:
            return None

        doc = record["doc"]
        if len(doc) > _CPF_MAX_LENGTH:
            result.db = IGNORADO
            self._warn(f"{self._label(result)}: documento com {len(doc)} dígitos não cabe no "
                       f"banco (máx. {_CPF_MAX_LENGTH}), ignorado no banco", result)
            return None

        defaults = {
            "nome_responsavel": (record.get("name") or "")[:_NOME_MAX_LENGTH],
            "telefone": (record.get("phone") or "")[:_TELEFONE_MAX_LENGTH],
            "email": record.get("email") or "",
        }

        try:
            if self.dry_run:
                cliente = Cliente.objects.filter(cpf=doc).first()
                result.db = EXISTENTE if cliente else CRIARIA
            else:
                cliente, created = Cliente.objects.get_or_create(cpf=doc, defaults=defaults)
                result.db = CRIADO if created else EXISTENTE
        except IntegrityError as exc:
            result.db = ERRO
            self._error(f"{self._label(result)}: erro no banco ({exc})", result)
            return None

        # Vincula IDs que já existem nas APIs (inclusive Nibo inativo).
        nibo_existing = self.nibo_map.get(doc)
        if nibo_existing and nibo_existing.get("id"):
            self._attach(cliente, "nibo_id", nibo_existing["id"], result)
        asaas_existing = self.asaas_map.get(doc)
        if asaas_existing and asaas_existing.get("id"):
            self._attach(cliente, "asaas_id", asaas_existing["id"], result)

        return cliente

    def _attach(self, cliente: Cliente | None, field_name: str, value: Any, result: ClienteResult) -> None:
        """Registra o ID externo no resultado e, fora do dry_run, grava no Cliente."""
        value = str(value)
        setattr(result, field_name, value)
        if cliente is None:
            return
        current = getattr(cliente, field_name)
        if current == value:
            return
        if current:
            self._warn(f"{self._label(result)}: {field_name} '{current}' substituído por '{value}'", result)
        if self.dry_run:
            result.messages.append(f"atualizaria {field_name}={value}")
            return
        setattr(cliente, field_name, value)
        cliente.save(update_fields=[field_name])
        result.messages.append(f"{field_name}={value} salvo")

    # ------------------------------------------------------------------
    # (4) Nibo
    # ------------------------------------------------------------------

    def _step_nibo(self, record: dict, result: ClienteResult, cliente: Cliente | None) -> None:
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
            self._attach(cliente, "nibo_id", nibo_id, result)
        else:
            self._warn(f"{self._label(result)}: Nibo não retornou o id do cliente criado", result)

    # ------------------------------------------------------------------
    # (5) Asaas
    # ------------------------------------------------------------------

    def _step_asaas(self, record: dict, result: ClienteResult, cliente: Cliente | None) -> None:
        if not self.sync_asaas:
            return

        existing = self.asaas_map.get(record["doc"])
        if existing:
            # asaas_id já foi vinculado ao Cliente na etapa do banco.
            result.asaas = EXISTENTE
            result.asaas_id = str(existing.get("id") or "") or None
            return

        if record.get("doc_type") == "OUTRO":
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
            self._attach(cliente, "asaas_id", response["id"], result)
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
