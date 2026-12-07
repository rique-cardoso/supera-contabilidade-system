from unittest import mock

from django.test import SimpleTestCase, override_settings

from services.nibo_client import MAX_RETRIES_429, PAGE_SIZE, NiboClient, NiboError
from services.tests.helpers import fake_response


def _customer(i, **extra):
    return {"id": f"id-{i}", "name": f"Cliente {i}", "documentNumber": f"{i:014d}", **extra}


@override_settings(NIBO_API_KEY="chave", NIBO_FIRM_ID="firm-1")
class NiboClientTests(SimpleTestCase):
    def setUp(self):
        self.client = NiboClient()
        patcher = mock.patch.object(self.client.session, "request")
        self.request = patcher.start()
        self.addCleanup(patcher.stop)
        sleep_patcher = mock.patch("services.nibo_client.time.sleep")
        self.sleep = sleep_patcher.start()
        self.addCleanup(sleep_patcher.stop)

    # Paginação OData -----------------------------------------------------

    def test_paginacao_odata_com_skip_e_formatos_variados(self):
        pagina1 = [_customer(i) for i in range(1, PAGE_SIZE + 1)]
        pagina2 = [_customer(i) for i in range(PAGE_SIZE + 1, PAGE_SIZE + 4)]
        self.request.side_effect = [
            fake_response(body={"items": pagina1}),
            fake_response(body={"value": pagina2}),
        ]

        clientes = self.client.fetch_all_customers()

        self.assertEqual(len(clientes), PAGE_SIZE + 3)
        params = [c.kwargs["params"] for c in self.request.call_args_list]
        self.assertEqual([p["$skip"] for p in params], [0, PAGE_SIZE])
        self.assertTrue(all(p["$top"] == PAGE_SIZE for p in params))
        method, url = self.request.call_args_list[0].args
        self.assertEqual(method, "GET")
        self.assertTrue(url.endswith("/accountingfirms/firm-1/customers"))

    def test_paginacao_aceita_lista_direta(self):
        self.request.return_value = fake_response(body=[_customer(1), _customer(2)])

        self.assertEqual(len(self.client.fetch_all_customers()), 2)
        self.assertEqual(self.request.call_count, 1)

    def test_trava_anti_loop_quando_pagina_repete_ids(self):
        pagina = [_customer(i) for i in range(1, PAGE_SIZE + 1)]
        self.request.side_effect = [fake_response(body={"items": pagina})] * 2 + [
            AssertionError("não deveria buscar uma terceira página")
        ]

        with self.assertLogs("services.nibo_client", "WARNING") as logs:
            clientes = self.client.fetch_all_customers()

        self.assertEqual(len(clientes), PAGE_SIZE)
        self.assertEqual(self.request.call_count, 2)
        self.assertIn("IDs repetidos", logs.output[0])

    def test_documento_aninhado_e_sem_documento(self):
        self.request.return_value = fake_response(body={"items": [
            {"id": "a", "document": {"number": "11.222.333/0001-81"}},
            {"id": "b", "documentNumber": None},
        ]})

        clientes = self.client.fetch_all_customers()

        self.assertEqual(list(clientes), ["11222333000181"])

    # Retry 429 -----------------------------------------------------------

    def test_retry_429_respeita_retry_after_e_depois_sucesso(self):
        self.request.side_effect = [
            fake_response(status=429, headers={"Retry-After": "3"}),
            fake_response(status=429),
            fake_response(body={"items": [_customer(1)]}),
        ]

        with self.assertLogs("services.nibo_client", "WARNING") as logs:
            clientes = self.client.fetch_all_customers()

        self.assertEqual(len(clientes), 1)
        self.assertEqual(self.request.call_count, 3)
        self.assertEqual(len(logs.output), 2)
        # 1ª: Retry-After=3; 2ª: backoff exponencial 2**2=4
        self.assertEqual([c.args[0] for c in self.sleep.call_args_list], [3.0, 4])

    def test_retry_429_desiste_apos_maximo_de_tentativas(self):
        self.request.return_value = fake_response(status=429)

        with self.assertLogs("services.nibo_client", "WARNING"), self.assertRaises(NiboError) as ctx:
            self.client.fetch_all_customers()

        self.assertEqual(ctx.exception.status_code, 429)
        self.assertEqual(self.request.call_count, MAX_RETRIES_429 + 1)
        self.assertEqual(self.sleep.call_count, MAX_RETRIES_429)

    def test_pausa_preventiva_quando_rate_limit_esta_acabando(self):
        self.request.return_value = fake_response(
            body={"items": [_customer(1)]}, headers={"X-RateLimit-Remaining": "1", "X-RateLimit-Reset": "7"}
        )

        self.client.fetch_all_customers()

        self.sleep.assert_called_once_with(7.0)

    # Inativos ------------------------------------------------------------

    def test_detecta_cliente_inativo_por_inactive_date(self):
        self.request.return_value = fake_response(body={"items": [
            _customer(1, inactiveDate="2025-01-10T00:00:00"),
            _customer(2, inactiveDate=None),
            _customer(3),
        ]})

        clientes = self.client.fetch_all_customers()

        self.assertTrue(clientes[f"{1:014d}"]["is_inactive"])
        self.assertFalse(clientes[f"{2:014d}"]["is_inactive"])
        self.assertFalse(clientes[f"{3:014d}"]["is_inactive"])

    # Criação -------------------------------------------------------------

    def test_create_dry_run_nao_envia(self):
        payload = self.client.create_customer({"code": "1", "name": "X", "doc": "12345678909"})

        self.assertEqual(payload["documentType"], 2)
        self.request.assert_not_called()

    def test_create_resposta_so_com_id(self):
        self.request.return_value = fake_response(body="guid-123")

        criado = self.client.create_customer({"code": "1", "name": "X", "doc": "12345"}, dry_run=False)

        self.assertEqual(criado["id"], "guid-123")
        self.assertEqual(criado["documentType"], 0)
