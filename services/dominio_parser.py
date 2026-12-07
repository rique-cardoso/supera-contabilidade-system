"""
Parser de planilhas de clientes/empresas exportadas pelo sistema Domínio.

Aceita arquivos .xls (via xlrd) e .xlsx (via openpyxl). Localiza dinamicamente
a linha de cabeçalho (aquela cuja coluna 0 é "Código"), mapeia as colunas pelo
nome do cabeçalho (ignorando colunas sem cabeçalho) e lê apenas as linhas em
que "Código" é numérico.

Uso:
    from services.dominio_parser import parse_dominio_file

    registros, avisos = parse_dominio_file("clientes.xls")
    # ou com um arquivo enviado (Django UploadedFile / file-like):
    registros, avisos = parse_dominio_file(request.FILES["arquivo"])
"""

from __future__ import annotations

import io
import os
import re
import unicodedata
from typing import Any, BinaryIO, Iterable

FIELDS = (
    "code",
    "name",
    "doc",
    "doc_type",
    "state_reg",
    "city_reg",
    "cep",
    "state",
    "city",
    "district",
    "street",
    "number",
    "complement",
    "email",
    "additional_emails",
    "phone",
)

# Cabeçalhos conhecidos (já normalizados: sem acento, minúsculos, só [a-z0-9]).
HEADER_ALIASES: dict[str, str] = {
    # code
    "codigo": "code",
    "cod": "code",
    # name
    "nome": "name",
    "razaosocial": "name",
    "nomerazaosocial": "name",
    "razaosocialnome": "name",
    "nomeempresa": "name",
    "empresa": "name",
    "cliente": "name",
    # doc
    "cnpj": "doc",
    "cpf": "doc",
    "cnpjcpf": "doc",
    "cpfcnpj": "doc",
    "inscricao": "doc",
    "numeroinscricao": "doc",
    "inscricaofederal": "doc",
    "documento": "doc",
    # state_reg
    "inscricaoestadual": "state_reg",
    "inscestadual": "state_reg",
    "ie": "state_reg",
    # city_reg
    "inscricaomunicipal": "city_reg",
    "inscmunicipal": "city_reg",
    "im": "city_reg",
    "ccm": "city_reg",
    # cep
    "cep": "cep",
    # state
    "uf": "state",
    "estado": "state",
    # city
    "municipio": "city",
    "cidade": "city",
    # district
    "bairro": "district",
    # street
    "endereco": "street",
    "logradouro": "street",
    "rua": "street",
    # number
    "numero": "number",
    "num": "number",
    "nro": "number",
    "no": "number",
    # complement
    "complemento": "complement",
    # email
    "email": "email",
    "emails": "email",
    "correioeletronico": "email",
    # phone
    "telefone": "phone",
    "fone": "phone",
    "telefones": "phone",
    "celular": "phone",
}

# Cabeçalhos de documento compostos, já normalizados. Cobre variações como
# "C.N.P.J./C.P.F./C.E.I./C.A.E.P.F." -> "cnpjcpfceicaepf", "CPF/CNPJ",
# "Nº CNPJ", "Número do CNPJ/CPF", "Inscrição (CNPJ/CPF)" etc.
_DOC_HEADER = re.compile(
    r"(?:inscricao|numero|nro|num|no|n)?(?:do|da|de)?"
    r"(?:cnpj|cpf|cei|caepf|cno)+"
)

_XLS_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_ZIP_MAGIC = b"PK\x03\x04"
_NON_DIGITS = re.compile(r"\D+")
_EMAIL_SPLIT = re.compile(r"[;,\s]+")
_PHONE_SPLIT = re.compile(r"[/;,|]+|\s+e\s+|\s+ou\s+", re.IGNORECASE)


# ---------------------------------------------------------------------------
# Helpers de normalização
# ---------------------------------------------------------------------------

def normalize_header(value: Any) -> str:
    """
    Remove acentos, pontuação, barras e espaços e deixa em minúsculas.

    'Código' -> 'codigo', 'Inscrição Estadual' -> 'inscricaoestadual',
    'C.N.P.J./C.P.F./C.E.I./C.A.E.P.F.' -> 'cnpjcpfceicaepf'.
    """
    if value is None:
        return ""
    text = unicodedata.normalize("NFKD", str(value))
    text = "".join(c for c in text if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9]", "", text.lower())


def cell_to_str(value: Any) -> str:
    """Converte valor de célula em string limpa (123.0 -> '123')."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, float):
        if value.is_integer():
            return str(int(value))
        return repr(value)
    return str(value).strip()


def only_digits(value: Any) -> str:
    return _NON_DIGITS.sub("", cell_to_str(value))


def classify_doc(doc: str) -> str:
    if len(doc) == 14:
        return "CNPJ"
    if len(doc) == 11:
        return "CPF"
    return "OUTRO"


def _is_numeric_code(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return True
    if isinstance(value, float):
        return value.is_integer()
    text = cell_to_str(value)
    return bool(text) and text.isdigit()


def _completeness(record: dict) -> int:
    return sum(1 for f in FIELDS if record.get(f) not in (None, ""))


# ---------------------------------------------------------------------------
# Leitura de arquivo -> linhas (lista de listas de valores)
# ---------------------------------------------------------------------------

def _read_bytes(source: str | os.PathLike | BinaryIO | bytes) -> tuple[bytes, str]:
    if isinstance(source, (bytes, bytearray)):
        return bytes(source), ""
    if isinstance(source, (str, os.PathLike)):
        with open(source, "rb") as fh:
            return fh.read(), str(source)
    name = getattr(source, "name", "") or ""
    if hasattr(source, "seek"):
        source.seek(0)
    data = source.read()
    return data, str(name)


def _iter_sheets_xls(data: bytes) -> Iterable[tuple[str, list[list[Any]]]]:
    try:
        import xlrd
    except ImportError as exc:  # pragma: no cover
        raise ImportError("Instale 'xlrd' para ler arquivos .xls (pip install xlrd)") from exc

    book = xlrd.open_workbook(file_contents=data)
    for sheet in book.sheets():
        rows = []
        for r in range(sheet.nrows):
            row = []
            for c in range(sheet.ncols):
                cell = sheet.cell(r, c)
                if cell.ctype == xlrd.XL_CELL_EMPTY or cell.ctype == xlrd.XL_CELL_BLANK:
                    row.append(None)
                else:
                    row.append(cell.value)
            rows.append(row)
        yield sheet.name, rows


def _iter_sheets_xlsx(data: bytes) -> Iterable[tuple[str, list[list[Any]]]]:
    import openpyxl

    wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    try:
        for ws in wb.worksheets:
            yield ws.title, [list(row) for row in ws.iter_rows(values_only=True)]
    finally:
        wb.close()


def _iter_sheets(data: bytes, filename: str) -> Iterable[tuple[str, list[list[Any]]]]:
    if data.startswith(_XLS_MAGIC):
        return _iter_sheets_xls(data)
    if data.startswith(_ZIP_MAGIC):
        return _iter_sheets_xlsx(data)
    head = data[:512].lstrip().lower()
    if head.startswith(b"<") and (b"<html" in head or b"<table" in head or b"<?xml" in head):
        raise ValueError(
            f"Arquivo '{filename or 'enviado'}' parece ser HTML/XML com extensão de planilha. "
            "Abra no Excel e salve como .xlsx ou .xls (Excel 97-2003)."
        )
    raise ValueError(f"Formato não reconhecido para '{filename or 'arquivo enviado'}'. Use .xls ou .xlsx.")


# ---------------------------------------------------------------------------
# Normalização de campos específicos
# ---------------------------------------------------------------------------

def _normalize_doc(raw: Any, warn) -> str:
    doc = only_digits(raw)
    # Célula numérica perde zeros à esquerda (ex.: CPF 01234567890 -> 1234567890).
    if doc and isinstance(raw, (int, float)) and not isinstance(raw, bool):
        target = 11 if len(doc) <= 11 else 14
        if len(doc) < target and len(doc) >= target - 3:
            warn(f"documento numérico '{doc}' completado com zeros à esquerda")
            doc = doc.zfill(target)
    return doc


def _normalize_cep(raw: Any, warn) -> str:
    cep = only_digits(raw)
    if cep and len(cep) < 8 and isinstance(raw, (int, float)) and not isinstance(raw, bool):
        cep = cep.zfill(8)
    if cep and len(cep) != 8:
        warn(f"CEP '{cell_to_str(raw)}' não tem 8 dígitos")
    return cep


def _normalize_emails(raw: Any, warn) -> tuple[str, str]:
    text = cell_to_str(raw)
    if not text:
        return "", ""
    emails, seen = [], set()
    for part in _EMAIL_SPLIT.split(text):
        part = part.strip().strip(".").lower()
        if not part or part in seen:
            continue
        seen.add(part)
        if "@" not in part:
            warn(f"e-mail inválido ignorado: '{part}'")
            continue
        emails.append(part)
    if not emails:
        return "", ""
    # Asaas espera additionalEmails separados por vírgula.
    return emails[0], ",".join(emails[1:])


def _normalize_phone(raw: Any, warn) -> str | None:
    text = cell_to_str(raw)
    if not text:
        return None
    digits = only_digits(text)
    if len(digits) in (10, 11):
        return digits
    # Pode haver mais de um telefone na célula: pega o primeiro válido.
    for part in _PHONE_SPLIT.split(text):
        d = only_digits(part)
        if len(d) in (10, 11):
            warn(f"múltiplos telefones em '{text}', usando {d}")
            return d
    warn(f"telefone '{text}' inválido ({len(digits)} dígitos), ignorado")
    return None


def _normalize_state(raw: Any, warn) -> str:
    state = cell_to_str(raw).upper()
    if state and not re.fullmatch(r"[A-Z]{2}", state):
        warn(f"UF '{state}' inválida")
    return state


# ---------------------------------------------------------------------------
# API pública
# ---------------------------------------------------------------------------

def _find_header(rows: list[list[Any]]) -> int | None:
    for idx, row in enumerate(rows):
        if row and normalize_header(row[0]) == "codigo":
            return idx
    return None


def resolve_header(value: Any) -> str | None:
    """Retorna o campo (FIELDS) correspondente ao cabeçalho, ou None."""
    key = normalize_header(value)
    if not key:
        return None
    field = HEADER_ALIASES.get(key)
    if field is None and _DOC_HEADER.fullmatch(key):
        field = "doc"
    return field


def _map_columns(header: list[Any], warnings: list[str]) -> dict[int, str]:
    mapping: dict[int, str] = {}
    for col, value in enumerate(header):
        if not normalize_header(value):
            continue  # coluna vazia
        field = resolve_header(value)
        if field is None:
            warnings.append(f"Coluna '{cell_to_str(value)}' (col {col}) não reconhecida, ignorada")
            continue
        if field in mapping.values():
            warnings.append(
                f"Coluna '{cell_to_str(value)}' (col {col}) duplicada para '{field}', ignorada"
            )
            continue
        mapping[col] = field
    return mapping


def _parse_row(row: list[Any], mapping: dict[int, str], line_no: int, warnings: list[str]) -> dict:
    raw = {field: (row[col] if col < len(row) else None) for col, field in mapping.items()}
    code = cell_to_str(raw.get("code"))
    prefix = f"Linha {line_no} (código {code})"

    def warn(msg: str) -> None:
        warnings.append(f"{prefix}: {msg}")

    doc = _normalize_doc(raw.get("doc"), warn)
    email, additional = _normalize_emails(raw.get("email"), warn)

    record = {
        "code": code,
        "name": cell_to_str(raw.get("name")),
        "doc": doc,
        "doc_type": classify_doc(doc),
        "state_reg": cell_to_str(raw.get("state_reg")),
        "city_reg": cell_to_str(raw.get("city_reg")),
        "cep": _normalize_cep(raw.get("cep"), warn),
        "state": _normalize_state(raw.get("state"), warn),
        "city": cell_to_str(raw.get("city")),
        "district": cell_to_str(raw.get("district")),
        "street": cell_to_str(raw.get("street")),
        "number": cell_to_str(raw.get("number")),
        "complement": cell_to_str(raw.get("complement")),
        "email": email,
        "additional_emails": additional,
        "phone": _normalize_phone(raw.get("phone"), warn),
    }

    if not record["name"]:
        warn("sem nome")
    if not doc:
        warn("sem documento (CNPJ/CPF)")
    elif record["doc_type"] == "OUTRO":
        warn(f"documento '{doc}' com {len(doc)} dígitos classificado como OUTRO")
    return record


def _deduplicate(records: list[dict], warnings: list[str]) -> list[dict]:
    """Deduplica por doc mantendo o registro mais completo (empate: o primeiro)."""
    result: list[dict] = []
    index_by_doc: dict[str, int] = {}
    for rec in records:
        doc = rec["doc"]
        if not doc:
            result.append(rec)
            continue
        if doc not in index_by_doc:
            index_by_doc[doc] = len(result)
            result.append(rec)
            continue
        pos = index_by_doc[doc]
        current = result[pos]
        if _completeness(rec) > _completeness(current):
            warnings.append(
                f"Documento {doc} duplicado: mantido código {rec['code']}, descartado código {current['code']}"
            )
            result[pos] = rec
        else:
            warnings.append(
                f"Documento {doc} duplicado: mantido código {current['code']}, descartado código {rec['code']}"
            )
    return result


def parse_dominio_file(
    source: str | os.PathLike | BinaryIO | bytes,
    filename: str | None = None,
) -> tuple[list[dict], list[str]]:
    """
    Lê uma planilha do Domínio (.xls/.xlsx).

    Retorna (registros, avisos):
      - registros: lista de dicts com as chaves de FIELDS
      - avisos: lista de strings descrevendo problemas encontrados

    Lança ValueError se o formato for inválido ou o cabeçalho não for encontrado.
    """
    data, detected_name = _read_bytes(source)
    filename = filename or detected_name
    warnings: list[str] = []

    for sheet_name, rows in _iter_sheets(data, filename):
        header_idx = _find_header(rows)
        if header_idx is None:
            continue

        mapping = _map_columns(rows[header_idx], warnings)
        missing = [f for f in ("name", "doc") if f not in mapping.values()]
        if missing:
            warnings.append(f"Aba '{sheet_name}': colunas obrigatórias ausentes: {', '.join(missing)}")

        records: list[dict] = []
        for offset, row in enumerate(rows[header_idx + 1:], start=header_idx + 2):
            if not row or not _is_numeric_code(row[0]):
                continue  # linhas de título, totais, rodapé, quebras de página etc.
            records.append(_parse_row(row, mapping, offset, warnings))

        return _deduplicate(records, warnings), warnings

    raise ValueError("Cabeçalho não encontrado: nenhuma linha com 'Código' na coluna A.")
