from unittest import mock

from django.test import SimpleTestCase, override_settings

from services.asaas_client import PAGE_LIMIT, AsaasClient, AsaasError
from services.tests.helpers import fake_response


@override_settings(ASAAS_API_KEY="$aact_hmlg_teste", ASAAS_BASE_URL="")
class AsaasClientTests(SimpleTestCase):
    def setUp(self):
        self.client = AsaasClient()
        patcher = mock.patch.object(self.client.session, "request")
        self.request = patcher.start()
        self.addCleanup(patcher.stop)

    def test_usa_sandbox_para_chave_de_homologacao(self):
        self.assertIn("sandbox", self.client.base_url)

    def test_paginacao_percorre_todas_as_paginas(self):
        self.request.side_effect = [
            fake_response(body={"hasMore": True, "data": [
                {"id": "cus_1", "cpfCnpj": "11.222.333/0001-81"},
                {"id": "cus_2", "cpfCnpj": "123.456.789-09"},
            ]}),
            fake_response(body={"hasMore": False, "data": [
                {"id": "cus_3", "cpfCnpj": "22333444000181"},
                {"id": "cus_sem_doc", "cpfCnpj": None},
            ]}),
        ]

        clientes = self.client.fetch_all_customers()

        self.assertEqual(set(clientes), {"11222333000181", "12345678909", "22333444000181"})
        self.assertEqual(clientes["11222333000181"]["id"], "cus_1")
        offsets = [c.kwargs["params"]["offset"] for c in self.request.call_args_list]
        self.assertEqual(offsets, [0, 2])
        self.assertTrue(all(c.kwargs["params"]["limit"] == PAGE_LIMIT for c in self.request.call_args_list))

    def test_paginacao_para_quando_pagina_vem_vazia(self):
        self.request.return_value = fake_response(body={"hasMore": True, "data": []})

        self.assertEqual(self.client.fetch_all_customers(), {})
        self.assertEqual(self.request.call_count, 1)

    def test_bloqueia_documento_invalido_sem_chamar_api(self):
        registro = {"code": "4", "name": "Doc Estranho", "doc": "12345"}

        for dry_run in (True, False):
            with self.subTest(dry_run=dry_run):
                with self.assertRaisesMessage(ValueError, "Documento inválido"):
                    self.client.create_customer(registro, dry_run=dry_run)
        self.request.assert_not_called()

    def test_bloqueia_documento_vazio(self):
        with self.assertRaises(ValueError):
            self.client.create_customer({"name": "Sem Doc", "doc": ""}, dry_run=False)
        self.request.assert_not_called()

    def test_dry_run_retorna_payload_sem_enviar(self):
        registro = {"code": "1", "name": "Empresa", "doc": "11222333000181", "phone": "11999998888", "email": ""}

        payload = self.client.create_customer(registro)

        self.assertEqual(payload["cpfCnpj"], "11222333000181")
        self.assertEqual(payload["mobilePhone"], "11999998888")
        self.assertNotIn("email", payload)
        self.request.assert_not_called()

    def test_erro_da_api_vira_asaas_error(self):
        self.request.return_value = fake_response(
            status=400, body={"errors": [{"code": "invalid_cpfCnpj", "description": "CPF inválido"}]}
        )

        with self.assertRaises(AsaasError) as ctx:
            self.client.create_customer({"name": "X", "doc": "12345678909"}, dry_run=False)
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertIn("invalid_cpfCnpj", str(ctx.exception))
