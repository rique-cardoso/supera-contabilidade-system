"""Utilitários compartilhados pelos testes dos services."""

import io
import json
from unittest import mock

import openpyxl


def make_xlsx(rows):
    """Gera os bytes de um .xlsx com as linhas informadas (lista de listas)."""
    wb = openpyxl.Workbook()
    ws = wb.active
    for row in rows:
        ws.append(row)
    buffer = io.BytesIO()
    wb.save(buffer)
    return buffer.getvalue()


def fake_response(status=200, body=None, headers=None):
    """Simula um requests.Response com o mínimo usado pelos clientes HTTP."""
    response = mock.Mock()
    response.status_code = status
    response.ok = 200 <= status < 400
    response.headers = headers or {}
    response.reason = "Reason"
    if body is None:
        response.content = b""
        response.text = ""
        response.json.side_effect = ValueError("sem corpo")
    else:
        response.text = json.dumps(body)
        response.content = response.text.encode()
        response.json.return_value = body
    return response
