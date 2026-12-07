"""
Cliente HTTP para a API do Nibo (Accountant API v1).

Uso:
    from services.nibo_client import NiboClient

    client = NiboClient()
    existentes = client.fetch_all_customers()          # {"12345678000199": {"id": ..., ...}, ...}
    payload = client.create_customer(registro)          # dry_run=True: só monta o payload
    criado = client.create_customer(registro, dry_run=False)

`registro` é um dict normalizado por services.dominio_parser.parse_dominio_file.
"""

from __future__ import annotations

import logging
import re
import time
from typing import Any

import requests
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured

logger = logging.getLogger(__name__)

BASE_URL = "https://api.nibo.com.br/accountant/api/v1"
DEFAULT_TIMEOUT = 30
PAGE_SIZE = 100

# Rate limit
RATE_LIMIT_THRESHOLD = 2          # pausa quando X-RateLimit-Remaining <= este valor
RATE_LIMIT_DEFAULT_PAUSE = 5      # segundos, quando a API não informa quando o limite reseta
RATE_LIMIT_MAX_PAUSE = 60
MAX_RETRIES_429 = 5
BACKOFF_BASE = 2                  # 2, 4, 8, 16, 32s

# documentType do Nibo
DOC_TYPE_OTHER = 0
DOC_TYPE_CNPJ = 1
DOC_TYPE_CPF = 2

_NON_DIGITS = re.compile(r"\D+")


class NiboError(Exception):
    """Erro retornado pela API do Nibo (ou falha de comunicação)."""

    def __init__(self, message: str, status_code: int | None = None, response_body: Any = None):
        super().__init__(message)
        self.status_code = status_code
        self.response_body = response_body


def _only_digits(value: Any) -> str:
    return _NON_DIGITS.sub("", str(value or ""))


def _clean_str(value: Any) -> str | None:
    if value is None:
        return None
    value = str(value).strip()
    return value or None


def _to_float(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


class NiboClient:
    def __init__(
        self,
        api_key: str | None = None,
        firm_id: str | None = None,
        base_url: str = BASE_URL,
        timeout: int = DEFAULT_TIMEOUT,
    ):
        self.api_key = api_key or getattr(settings, "NIBO_API_KEY", "")
        if not self.api_key:
            raise ImproperlyConfigured("NIBO_API_KEY não configurada.")
        self.firm_id = firm_id or getattr(settings, "NIBO_FIRM_ID", "")
        if not self.firm_id:
            raise ImproperlyConfigured("NIBO_FIRM_ID não configurado.")
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

        self.session = requests.Session()
        self.session.headers.update({
            "X-API-Key": self.api_key,
            "Metadata": "*",
            "accept": "application/json",
            "content-type": "application/json",
        })

    # ------------------------------------------------------------------
    # HTTP / rate limit
    # ------------------------------------------------------------------

    def _request(self, method: str, path: str, **kwargs) -> Any:
        url = f"{self.base_url}/{path.lstrip('/')}"
        attempt = 0
        while True:
            try:
                response = self.session.request(method, url, timeout=self.timeout, **kwargs)
            except requests.Timeout as exc:
                raise NiboError(f"Nibo {method} {path}: timeout após {self.timeout}s") from exc
            except requests.RequestException as exc:
                raise NiboError(f"Nibo {method} {path}: falha de conexão ({exc})") from exc

            if response.status_code == 429 and attempt < MAX_RETRIES_429:
                attempt += 1
                wait = self._retry_after(response) or BACKOFF_BASE ** attempt
                wait = min(wait, RATE_LIMIT_MAX_PAUSE)
                logger.warning(
                    "Nibo %s %s: HTTP 429, tentativa %d/%d, aguardando %.1fs",
                    method, path, attempt, MAX_RETRIES_429, wait,
                )
                time.sleep(wait)
                continue

            self._respect_rate_limit(response)

            if not response.ok:
                raise NiboError(
                    self._format_error(method, path, response),
                    status_code=response.status_code,
                    response_body=self._safe_json(response),
                )

            if not response.content:
                return {}
            body = self._safe_json(response)
            if body is None:
                raise NiboError(
                    f"Nibo {method} {path}: resposta não-JSON (HTTP {response.status_code}): "
                    f"{response.text[:500]}",
                    status_code=response.status_code,
                )
            return body

    @staticmethod
    def _retry_after(response: requests.Response) -> float | None:
        """Segundos indicados por Retry-After (formato numérico), se houver."""
        value = _to_float(response.headers.get("Retry-After"))
        return value if value and value > 0 else None

    def _respect_rate_limit(self, response: requests.Response) -> None:
        """Pausa preventivamente quando restam poucas requisições na janela atual."""
        remaining = _to_float(response.headers.get("X-RateLimit-Remaining"))
        if remaining is None or remaining > RATE_LIMIT_THRESHOLD:
            return

        wait = self._retry_after(response)
        if wait is None:
            reset = _to_float(response.headers.get("X-RateLimit-Reset"))
            if reset is not None:
                # Pode vir como epoch (segundos) ou como segundos restantes.
                wait = reset - time.time() if reset > 1_000_000_000 else reset
        if wait is None or wait <= 0:
            wait = RATE_LIMIT_DEFAULT_PAUSE
        wait = min(wait, RATE_LIMIT_MAX_PAUSE)

        logger.info("Nibo: X-RateLimit-Remaining=%s, pausando %.1fs", int(remaining), wait)
        time.sleep(wait)

    @staticmethod
    def _safe_json(response: requests.Response) -> Any:
        try:
            return response.json()
        except ValueError:
            return None

    def _format_error(self, method: str, path: str, response: requests.Response) -> str:
        body = self._safe_json(response)
        details = ""
        if isinstance(body, dict):
            for key in ("message", "Message", "error", "errors", "detail", "title"):
                if body.get(key):
                    details = str(body[key])
                    break
        elif isinstance(body, list):
            details = "; ".join(str(item) for item in body)
        if not details:
            details = (response.text or "").strip()[:500] or response.reason or "sem detalhes"

        hint = {
            401: " (verifique NIBO_API_KEY)",
            403: " (chave sem permissão para este escritório)",
            404: " (verifique NIBO_FIRM_ID)",
            429: " (limite de requisições excedido após retentativas)",
        }.get(response.status_code, "")
        return f"Nibo {method} {path} falhou com HTTP {response.status_code}{hint}: {details[:500]}"

    @staticmethod
    def _extract_items(page: Any) -> list[dict]:
        """A API OData pode devolver {"items": [...]}, {"value": [...]} ou a lista direto."""
        if isinstance(page, list):
            return page
        if isinstance(page, dict):
            for key in ("items", "value", "data"):
                if isinstance(page.get(key), list):
                    return page[key]
        return []

    # ------------------------------------------------------------------
    # Clientes
    # ------------------------------------------------------------------

    @property
    def _customers_path(self) -> str:
        return f"/accountingfirms/{self.firm_id}/customers"

    @staticmethod
    def _customer_doc(customer: dict) -> str:
        doc = customer.get("documentNumber")
        if not doc and isinstance(customer.get("document"), dict):
            doc = customer["document"].get("number")
        return _only_digits(doc or customer.get("document"))

    @staticmethod
    def _extract_total(page: Any) -> int | None:
        """metadata.totalAllItems (enviado quando o header Metadata: * está presente)."""
        if not isinstance(page, dict):
            return None
        metadata = page.get("metadata")
        if isinstance(metadata, dict):
            total = metadata.get("totalAllItems")
            if isinstance(total, (int, float)) and not isinstance(total, bool):
                return int(total)
        return None

    def fetch_all_customers(self) -> dict[str, dict]:
        """
        Retorna {documento só dígitos: {"id", "name", "code", "is_inactive"}} de todos os
        clientes do escritório (ativos e inativos). Clientes sem documento são ignorados.

        Pagina com OData ($top/$skip/$orderby=name) até atingir metadata.totalAllItems
        (ou uma página incompleta, quando o total não vier). Se o mesmo documento
        aparecer ativo e inativo, prevalece o ativo.
        """
        customers: dict[str, dict] = {}
        seen_ids: set[str] = set()
        skip = 0
        total: int | None = None
        max_pages: int | None = None
        pages = 0

        while True:
            page = self._request(
                "GET",
                self._customers_path,
                params={"$top": PAGE_SIZE, "$skip": skip, "$orderby": "name"},
            )
            pages += 1
            items = self._extract_items(page)
            if total is None:
                total = self._extract_total(page)
                if total is not None:
                    # Trava anti-loop: nunca mais páginas do que o total permite (+1 de folga).
                    max_pages = total // PAGE_SIZE + 2
            if not items:
                break

            new_in_page = 0
            for customer in items:
                customer_id = str(customer.get("id") or "")
                if customer_id:
                    if customer_id in seen_ids:
                        continue
                    seen_ids.add(customer_id)
                new_in_page += 1

                doc = self._customer_doc(customer)
                if not doc:
                    continue
                entry = {
                    "id": customer.get("id"),
                    "name": customer.get("name"),
                    "code": customer.get("code"),
                    "is_inactive": customer.get("inactiveDate") is not None,
                }
                current = customers.get(doc)
                if current is None or (current["is_inactive"] and not entry["is_inactive"]):
                    customers[doc] = entry

            # Trava anti-loop: se a página só trouxe IDs já vistos, a paginação não está avançando.
            if new_in_page == 0:
                logger.warning(
                    "Nibo: página com $skip=%d só trouxe IDs repetidos; interrompendo paginação.", skip
                )
                break
            skip += len(items)
            if total is not None:
                if skip >= total:
                    break
                if max_pages is not None and pages >= max_pages:
                    logger.warning(
                        "Nibo: %d páginas lidas sem atingir totalAllItems=%d; interrompendo paginação.",
                        pages, total,
                    )
                    break
            elif len(items) < PAGE_SIZE:
                break

        return customers

    @staticmethod
    def build_customer_payload(record: dict) -> dict:
        """Monta o payload do POST de cliente a partir de um registro do parser, omitindo vazios."""
        name = _clean_str(record.get("name"))
        if not name:
            raise ValueError(f"Cliente '{record.get('code') or record.get('doc')}' sem nome.")

        doc = _only_digits(record.get("doc"))
        if len(doc) == 14:
            doc_type = DOC_TYPE_CNPJ
        elif len(doc) == 11:
            doc_type = DOC_TYPE_CPF
        else:
            doc_type = DOC_TYPE_OTHER

        address = {
            "city": _clean_str(record.get("city")),
            "state": _clean_str(record.get("state")),
            "street": _clean_str(record.get("street")),
            "number": _clean_str(record.get("number")),
            "complement": _clean_str(record.get("complement")),
            "district": _clean_str(record.get("district")),
            "postalCode": _only_digits(record.get("cep")) or None,
        }
        address = {k: v for k, v in address.items() if v is not None}

        payload = {
            "name": name,
            "code": _clean_str(record.get("code")),
            "documentNumber": doc or None,
            "documentType": doc_type,
            "stateRegistration": _clean_str(record.get("state_reg")),
            "cityRegistration": _clean_str(record.get("city_reg")),
        }
        payload = {k: v for k, v in payload.items() if v is not None}
        if address:
            payload["address"] = address
        return payload

    def create_customer(self, record: dict, dry_run: bool = True) -> dict:
        """
        Cria o cliente no Nibo.

        dry_run=True (padrão): valida e retorna o payload sem enviar nada.
        dry_run=False: envia POST /accountingfirms/{firm_id}/customers e retorna a resposta.
        Lança ValueError para dados inválidos e NiboError para erros da API.
        """
        payload = self.build_customer_payload(record)
        if dry_run:
            return payload
        response = self._request("POST", self._customers_path, json=payload)
        # Alguns endpoints do Nibo devolvem só o ID (string/GUID) do recurso criado.
        if not isinstance(response, dict):
            return {"id": response, **payload}
        return response
