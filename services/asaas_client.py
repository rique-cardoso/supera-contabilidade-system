"""
Cliente HTTP para a API v3 do Asaas.

Uso:
    from services.asaas_client import AsaasClient

    client = AsaasClient()
    existentes = client.fetch_all_customers()          # {"12345678000199": {...}, ...}
    payload = client.create_customer(registro)          # dry_run=True: só monta o payload
    criado = client.create_customer(registro, dry_run=False)

`registro` é um dict normalizado por services.dominio_parser.parse_dominio_file.
"""

from __future__ import annotations

import re
from typing import Any

import requests
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured

PRODUCTION_URL = "https://api.asaas.com/v3"
SANDBOX_URL = "https://api-sandbox.asaas.com/v3"
DEFAULT_TIMEOUT = 30
PAGE_LIMIT = 100

_NON_DIGITS = re.compile(r"\D+")


class AsaasError(Exception):
    """Erro retornado pela API do Asaas (ou falha de comunicação)."""

    def __init__(self, message: str, status_code: int | None = None, response_body: Any = None):
        super().__init__(message)
        self.status_code = status_code
        self.response_body = response_body


def _only_digits(value: Any) -> str:
    return _NON_DIGITS.sub("", str(value or ""))


def _resolve_base_url(api_key: str) -> str:
    """Usa ASAAS_BASE_URL se definido; senão infere pelo prefixo da chave (_hmlg_ = sandbox)."""
    explicit = getattr(settings, "ASAAS_BASE_URL", "")
    if explicit:
        return explicit.rstrip("/")
    return SANDBOX_URL if "_hmlg_" in api_key else PRODUCTION_URL


class AsaasClient:
    def __init__(self, api_key: str | None = None, base_url: str | None = None, timeout: int = DEFAULT_TIMEOUT):
        self.api_key = api_key or getattr(settings, "ASAAS_API_KEY", "")
        if not self.api_key:
            raise ImproperlyConfigured("ASAAS_API_KEY não configurada.")
        self.base_url = (base_url or _resolve_base_url(self.api_key)).rstrip("/")
        self.timeout = timeout

        self.session = requests.Session()
        self.session.headers.update({
            "access_token": self.api_key,
            "User-Agent": "SuperaContabilidadeSystem",
            "accept": "application/json",
            "content-type": "application/json",
        })

    # ------------------------------------------------------------------
    # HTTP
    # ------------------------------------------------------------------

    def _request(self, method: str, path: str, **kwargs) -> dict:
        url = f"{self.base_url}/{path.lstrip('/')}"
        try:
            response = self.session.request(method, url, timeout=self.timeout, **kwargs)
        except requests.Timeout as exc:
            raise AsaasError(f"Asaas {method} {path}: timeout após {self.timeout}s") from exc
        except requests.RequestException as exc:
            raise AsaasError(f"Asaas {method} {path}: falha de conexão ({exc})") from exc

        if not response.ok:
            raise AsaasError(
                self._format_error(method, path, response),
                status_code=response.status_code,
                response_body=self._safe_json(response),
            )

        body = self._safe_json(response)
        if not isinstance(body, dict):
            raise AsaasError(
                f"Asaas {method} {path}: resposta não-JSON (HTTP {response.status_code}): "
                f"{response.text[:500]}",
                status_code=response.status_code,
            )
        return body

    @staticmethod
    def _safe_json(response: requests.Response) -> Any:
        try:
            return response.json()
        except ValueError:
            return None

    def _format_error(self, method: str, path: str, response: requests.Response) -> str:
        body = self._safe_json(response)
        details = ""
        if isinstance(body, dict) and isinstance(body.get("errors"), list):
            parts = []
            for err in body["errors"]:
                if isinstance(err, dict):
                    code = err.get("code")
                    desc = err.get("description") or ""
                    parts.append(f"[{code}] {desc}" if code else desc)
                else:
                    parts.append(str(err))
            details = "; ".join(p for p in parts if p)
        if not details:
            details = (response.text or "").strip()[:500] or response.reason or "sem detalhes"

        hint = {
            401: " (verifique ASAAS_API_KEY e o ambiente sandbox/produção)",
            403: " (chave sem permissão ou IP não autorizado)",
            429: " (limite de requisições excedido, tente novamente mais tarde)",
        }.get(response.status_code, "")
        return f"Asaas {method} {path} falhou com HTTP {response.status_code}{hint}: {details}"

    # ------------------------------------------------------------------
    # Clientes
    # ------------------------------------------------------------------

    def fetch_all_customers(self) -> dict[str, dict]:
        """Retorna {cpfCnpj só dígitos: dados do cliente} de todos os clientes do Asaas."""
        customers: dict[str, dict] = {}
        offset = 0
        while True:
            page = self._request("GET", "/customers", params={"limit": PAGE_LIMIT, "offset": offset})
            data = page.get("data") or []
            for customer in data:
                doc = _only_digits(customer.get("cpfCnpj"))
                if doc:
                    customers[doc] = customer
            if not page.get("hasMore") or not data:
                break
            offset += len(data)
        return customers

    @staticmethod
    def build_customer_payload(record: dict) -> dict:
        """Monta o payload do POST /customers a partir de um registro do parser, omitindo vazios."""
        doc = _only_digits(record.get("doc"))
        if len(doc) not in (11, 14):
            raise ValueError(
                f"Documento inválido para o cliente '{record.get('name') or record.get('code')}': "
                f"'{doc}' tem {len(doc)} dígitos (esperado 11 para CPF ou 14 para CNPJ)."
            )
        name = str(record.get("name") or "").strip()
        if not name:
            raise ValueError(f"Cliente com documento {doc} sem nome.")

        phone = _only_digits(record.get("phone"))
        # Asaas valida mobilePhone como celular; telefone fixo (10 dígitos) vai em "phone".
        phone_field = "mobilePhone" if len(phone) == 11 else "phone"

        fields = {
            "name": name,
            "cpfCnpj": doc,
            "email": record.get("email"),
            "additionalEmails": record.get("additional_emails"),
            phone_field: phone,
            "postalCode": _only_digits(record.get("cep")),
            "address": record.get("street"),
            "addressNumber": record.get("number"),
            "complement": record.get("complement"),
            "province": record.get("district"),
            "stateInscription": record.get("state_reg"),
            "municipalInscription": record.get("city_reg"),
            "externalReference": record.get("code"),
        }
        payload = {}
        for key, value in fields.items():
            if value is None:
                continue
            value = str(value).strip()
            if value:
                payload[key] = value
        return payload

    def create_customer(self, record: dict, dry_run: bool = True) -> dict:
        """
        Cria o cliente no Asaas.

        dry_run=True (padrão): valida e retorna o payload sem enviar nada.
        dry_run=False: envia POST /customers e retorna o cliente criado.
        Lança ValueError para dados inválidos e AsaasError para erros da API.
        """
        payload = self.build_customer_payload(record)
        if dry_run:
            return payload
        return self._request("POST", "/customers", json=payload)
