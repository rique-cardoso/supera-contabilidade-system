from unittest import mock

from django.test import TestCase

from clientes.models import Cliente, Empresa, EnderecoEmpresa
from services.asaas_client import AsaasClient, AsaasError
from services.nibo_client import NiboClient
from services.sync_orchestrator import (
    CRIADO, CRIARIA, DESATIVADO, ERRO, EXISTENTE, IGNORADO, SyncOrchestrator, format_cnpj, format_cpf,
)


def _rec(code, name, doc, doc_type=None, **extra):
    doc_type = doc_type or {14: "CNPJ", 11: "CPF"}.get(len(doc), "OUTRO")
    return {"code": code, "name": name, "doc": doc, "doc_type": doc_type,
            "email": "", "additional_emails": "", "phone": None, **extra}


ENDERECO = {"street": "Rua A", "number": "10", "district": "Centro", "city": "São Paulo",
            "state": "SP", "cep": "01001000", "complement": "Sala 1"}

REGISTROS = [
    _rec("1", "Ativa no Nibo", "11222333000181"),
    _rec("2", "Inativa no Nibo", "22333444000181", **ENDERECO),
    _rec("3", "Pessoa Nova", "12345678909", email="p@x.com", phone="11999998888"),
    _rec("4", "Doc Estranho", "12345"),
]


class FakeNibo:
    """Nibo em memória: o create grava no 'servidor' para testar idempotência."""

    def __init__(self, existentes=None):
        self.server = dict(existentes or {})
        self.create_customer = mock.Mock(side_effect=self._create)
        self.fetch_all_customers = mock.Mock(side_effect=lambda: {k: dict(v) for k, v in self.server.items()})

    def _create(self, record, dry_run=True):
        payload = NiboClient.build_customer_payload(record)
        if dry_run:
            return payload
        novo = {"id": f"nibo-{record['code']}", "is_inactive": False}
        self.server[record["doc"]] = novo
        return {**novo, **payload}


class FakeAsaas:
    def __init__(self, existentes=None):
        self.server = dict(existentes or {})
        self.create_customer = mock.Mock(side_effect=self._create)
        self.fetch_all_customers = mock.Mock(side_effect=lambda: {k: dict(v) for k, v in self.server.items()})

    def _create(self, record, dry_run=True):
        payload = AsaasClient.build_customer_payload(record)
        if dry_run:
            return payload
        novo = {"id": f"cus_{record['code']}", **payload}
        self.server[record["doc"]] = novo
        return novo


class SyncOrchestratorTests(TestCase):
    def setUp(self):
        self.nibo = FakeNibo({
            "11222333000181": {"id": "nibo-ativo", "is_inactive": False},
            "22333444000181": {"id": "nibo-inativo", "is_inactive": True},
        })
        self.asaas = FakeAsaas({"11222333000181": {"id": "cus_existente"}})
        patcher = mock.patch(
            "services.sync_orchestrator.parse_dominio_file", side_effect=lambda *a, **k: ([dict(r) for r in REGISTROS], [])
        )
        self.parse = patcher.start()
        self.addCleanup(patcher.stop)

    def run_sync(self, dry_run, **flags):
        orchestrator = SyncOrchestrator(dry_run=dry_run, nibo_client=self.nibo, asaas_client=self.asaas, **flags)
        report = orchestrator.run(b"planilha")
        return report, {c.code: c for c in report.clientes}

    # dry_run --------------------------------------------------------------

    def test_dry_run_nao_grava_nem_cria(self):
        report, por_codigo = self.run_sync(dry_run=True)

        self.assertEqual(Cliente.objects.count(), 0)
        self.assertEqual(Empresa.objects.count(), 0)
        self.assertTrue(all(c.kwargs["dry_run"] is True for c in self.nibo.create_customer.call_args_list))
        self.assertTrue(all(c.kwargs["dry_run"] is True for c in self.asaas.create_customer.call_args_list))
        self.assertEqual(set(self.nibo.server), {"11222333000181", "22333444000181"})
        self.assertEqual(set(self.asaas.server), {"11222333000181"})

        self.assertEqual([por_codigo[c].db for c in "1234"], [CRIARIA, CRIARIA, CRIARIA, IGNORADO])
        self.assertEqual([por_codigo[c].db_model for c in "1234"], ["empresa", "empresa", "cliente", ""])
        self.assertEqual([por_codigo[c].nibo for c in "1234"], [EXISTENTE, IGNORADO, CRIARIA, CRIARIA])
        self.assertEqual([por_codigo[c].asaas for c in "1234"], [EXISTENTE, CRIARIA, CRIARIA, IGNORADO])
        self.assertEqual(report.summary["nibo"][CRIARIA], 2)

    def test_dry_run_nao_altera_registros_existentes(self):
        Empresa.objects.create(nome_empresa="Já cadastrada", cnpj="11.222.333/0001-81", cnae="")

        _, por_codigo = self.run_sync(dry_run=True)

        empresa = Empresa.objects.get()
        self.assertIsNone(empresa.nibo_id)
        self.assertIsNone(empresa.asaas_id)
        self.assertEqual(por_codigo["1"].db, EXISTENTE)
        self.assertIn("atualizaria nibo_id=nibo-ativo", por_codigo["1"].messages)
        self.assertEqual(Cliente.objects.count(), 0)

    # Mapeamento Supera ----------------------------------------------------

    def test_cpf_vira_cliente_e_cnpj_vira_empresa_com_endereco(self):
        report, por_codigo = self.run_sync(dry_run=False)

        pessoa = Cliente.objects.get()
        self.assertEqual(
            (pessoa.cpf, pessoa.nome_responsavel, pessoa.email, pessoa.telefone, pessoa.nibo_id, pessoa.asaas_id),
            ("123.456.789-09", "Pessoa Nova", "p@x.com", "11999998888", "nibo-3", "cus_3"),
        )
        self.assertEqual(por_codigo["3"].db_id, pessoa.pk)

        empresas = {e.cnpj: e for e in Empresa.objects.all()}
        self.assertEqual(set(empresas), {"11.222.333/0001-81", "22.333.444/0001-81"})
        ativa = empresas["11.222.333/0001-81"]
        self.assertEqual((ativa.nome_empresa, ativa.nibo_id, ativa.asaas_id, ativa.cliente, ativa.cnae),
                         ("Ativa no Nibo", "nibo-ativo", "cus_existente", None, ""))
        self.assertFalse(EnderecoEmpresa.objects.filter(empresa=ativa).exists())

        inativa = empresas["22.333.444/0001-81"]
        self.assertEqual((inativa.nibo_id, inativa.asaas_id), ("nibo-inativo", "cus_2"))
        end = inativa.endereco
        self.assertEqual(
            (end.logradouro, end.numero, end.complemento, end.bairro, end.cidade, end.estado, end.cep),
            ("Rua A", "10", "Sala 1", "Centro", "São Paulo", "SP", "01001-000"),
        )

        self.assertEqual(por_codigo["4"].db, IGNORADO)
        self.assertTrue(any("não é CPF nem CNPJ" in a for a in report.avisos))
        self.assertTrue(any("inativo no Nibo" in a for a in report.avisos))
        self.assertTrue(any("não é CPF/CNPJ" in a for a in report.avisos))
        self.assertTrue(any("2 empresa(s) criada(s)" in a for a in report.avisos))
        self.assertEqual(report.erros, [])

    def test_nao_duplica_registros_cadastrados_com_mascara(self):
        """O cadastro manual grava CPF/CNPJ formatados; a sincronização deve reconhecê-los."""
        responsavel = Cliente.objects.create(nome_responsavel="Pessoa Antiga", telefone="", email="",
                                             cpf="123.456.789-09")
        empresa = Empresa.objects.create(cliente=responsavel, nome_empresa="Ativa Ltda",
                                         cnpj="11.222.333/0001-81", cnae="4567-8/94")

        _, por_codigo = self.run_sync(dry_run=False)

        self.assertEqual(Cliente.objects.count(), 1)
        self.assertEqual(Empresa.objects.count(), 2)  # só a "Inativa no Nibo" é nova
        self.assertEqual((por_codigo["1"].db, por_codigo["3"].db), (EXISTENTE, EXISTENTE))

        responsavel.refresh_from_db()
        empresa.refresh_from_db()
        # Dados existentes não são sobrescritos; vazios são completados.
        self.assertEqual(responsavel.nome_responsavel, "Pessoa Antiga")
        self.assertEqual((responsavel.email, responsavel.telefone), ("p@x.com", "11999998888"))
        self.assertEqual((empresa.nome_empresa, empresa.cliente, empresa.cnae),
                         ("Ativa Ltda", responsavel, "4567-8/94"))
        self.assertEqual((empresa.nibo_id, empresa.asaas_id), ("nibo-ativo", "cus_existente"))
        self.assertEqual((responsavel.nibo_id, responsavel.asaas_id), ("nibo-3", "cus_3"))

    def test_empresa_existente_sem_endereco_ganha_endereco(self):
        Empresa.objects.create(nome_empresa="Inativa", cnpj="22.333.444/0001-81", cnae="")

        self.run_sync(dry_run=False)

        self.assertEqual(Empresa.objects.get(cnpj="22.333.444/0001-81").endereco.logradouro, "Rua A")

    # Idempotência ---------------------------------------------------------

    def test_idempotencia_segunda_execucao_nao_duplica(self):
        self.run_sync(dry_run=False)
        self.nibo.create_customer.reset_mock()
        self.asaas.create_customer.reset_mock()
        snap_cli = list(Cliente.objects.order_by("cpf").values("cpf", "nibo_id", "asaas_id"))
        snap_emp = list(Empresa.objects.order_by("cnpj").values("cnpj", "nibo_id", "asaas_id"))

        report, por_codigo = self.run_sync(dry_run=False)

        self.nibo.create_customer.assert_not_called()
        self.asaas.create_customer.assert_not_called()
        self.assertEqual(list(Cliente.objects.order_by("cpf").values("cpf", "nibo_id", "asaas_id")), snap_cli)
        self.assertEqual(list(Empresa.objects.order_by("cnpj").values("cnpj", "nibo_id", "asaas_id")), snap_emp)
        self.assertEqual(EnderecoEmpresa.objects.count(), 1)
        self.assertEqual([por_codigo[c].db for c in "1234"], [EXISTENTE, EXISTENTE, EXISTENTE, IGNORADO])
        self.assertEqual([por_codigo[c].nibo for c in "1234"], [EXISTENTE, IGNORADO, EXISTENTE, EXISTENTE])
        self.assertEqual([por_codigo[c].asaas for c in "1234"], [EXISTENTE, EXISTENTE, EXISTENTE, IGNORADO])
        self.assertEqual(report.summary["db"][CRIADO], 0)

    def test_idempotencia_vincula_ids_quando_banco_foi_perdido(self):
        """Clientes já criados nas APIs mas ausentes no banco são vinculados, não recriados."""
        self.run_sync(dry_run=False)
        Cliente.objects.all().delete()
        Empresa.objects.all().delete()
        self.nibo.create_customer.reset_mock()
        self.asaas.create_customer.reset_mock()

        self.run_sync(dry_run=False)

        self.nibo.create_customer.assert_not_called()
        self.asaas.create_customer.assert_not_called()
        pessoa = Cliente.objects.get(cpf=format_cpf("12345678909"))
        self.assertEqual((pessoa.nibo_id, pessoa.asaas_id), ("nibo-3", "cus_3"))
        empresa = Empresa.objects.get(cnpj=format_cnpj("22333444000181"))
        self.assertEqual((empresa.nibo_id, empresa.asaas_id), ("nibo-inativo", "cus_2"))

    # Mapas e destinos -----------------------------------------------------

    def test_mapas_carregados_uma_unica_vez(self):
        self.run_sync(dry_run=False)

        self.nibo.fetch_all_customers.assert_called_once()
        self.asaas.fetch_all_customers.assert_called_once()

    def test_destinos_desativados_nao_sao_consultados(self):
        _, por_codigo = self.run_sync(dry_run=False, sync_nibo=False, sync_asaas=False)

        self.nibo.fetch_all_customers.assert_not_called()
        self.asaas.fetch_all_customers.assert_not_called()
        self.assertEqual((Cliente.objects.count(), Empresa.objects.count()), (1, 2))
        self.assertEqual({c.nibo for c in por_codigo.values()}, {DESATIVADO})
        self.assertEqual({c.asaas for c in por_codigo.values()}, {DESATIVADO})

    def test_sem_supera_nao_grava_nada_no_banco(self):
        _, por_codigo = self.run_sync(dry_run=False, sync_db=False)

        self.assertEqual((Cliente.objects.count(), Empresa.objects.count()), (0, 0))
        self.assertEqual(por_codigo["3"].db, DESATIVADO)
        self.assertEqual(por_codigo["3"].nibo, CRIADO)
        self.assertEqual(por_codigo["3"].nibo_id, "nibo-3")

    def test_erro_em_um_cliente_nao_interrompe_os_demais(self):
        original = self.asaas.create_customer.side_effect

        def falha_no_3(record, dry_run=True):
            if record["code"] == "3":
                raise AsaasError("HTTP 400: CPF inválido", status_code=400)
            return original(record, dry_run=dry_run)

        self.asaas.create_customer.side_effect = falha_no_3

        with self.assertLogs("services.sync_orchestrator", "WARNING"):
            report, por_codigo = self.run_sync(dry_run=False)

        self.assertEqual(por_codigo["3"].asaas, ERRO)
        self.assertEqual(por_codigo["2"].asaas, CRIADO)
        self.assertEqual(por_codigo["3"].nibo, CRIADO)
        self.assertEqual(len(report.erros), 1)
        self.assertIsNone(Cliente.objects.get().asaas_id)

    def test_registro_sem_documento_e_ignorado(self):
        self.parse.side_effect = lambda *a, **k: ([_rec("9", "Sem Doc", "", doc_type="OUTRO")], [])

        report, _ = self.run_sync(dry_run=False)

        self.assertEqual(report.clientes, [])
        self.assertEqual(Cliente.objects.count(), 0)
        self.nibo.create_customer.assert_not_called()
        self.assertTrue(any("sem documento" in a for a in report.avisos))

    def test_relatorio_serializavel_com_resumo_por_destino(self):
        report, _ = self.run_sync(dry_run=True)

        data = report.to_dict()
        self.assertEqual(set(data["summary"]), {"db", "nibo", "asaas"})
        self.assertEqual(data["summary"]["db"], {CRIADO: 0, CRIARIA: 3, EXISTENTE: 0, IGNORADO: 1, ERRO: 0})
        self.assertIn("db_model", data["clientes"][0])


class LimiteCriacoesExternasTests(TestCase):
    """Trava de lotes grandes (max_external_creates) usada pela interface web."""

    def setUp(self):
        # 5 CPFs novos + 1 já existente nos dois destinos + 1 inativo no Nibo + 1 doc inválido.
        self.registros = [_rec(str(i), f"Pessoa {i}", f"{10000000000 + i}") for i in range(5)]
        self.registros += [
            _rec("ex", "Existente", "11222333000181"),
            _rec("in", "Inativo Nibo", "22333444000181"),
            _rec("ou", "Doc Estranho", "12345"),
        ]
        self.nibo = FakeNibo({
            "11222333000181": {"id": "nibo-ativo", "is_inactive": False},
            "22333444000181": {"id": "nibo-inativo", "is_inactive": True},
        })
        self.asaas = FakeAsaas({
            "11222333000181": {"id": "cus_existente"},
            "22333444000181": {"id": "cus_inativo"},
        })
        patcher = mock.patch(
            "services.sync_orchestrator.parse_dominio_file",
            side_effect=lambda *a, **k: ([dict(r) for r in self.registros], []),
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_sync(self, dry_run, limite):
        orchestrator = SyncOrchestrator(dry_run=dry_run, nibo_client=self.nibo, asaas_client=self.asaas,
                                        max_external_creates=limite)
        return orchestrator.run(b"planilha")

    def test_contagem_ignora_existentes_inativos_e_docs_invalidos(self):
        report = self.run_sync(dry_run=True, limite=5)

        self.assertEqual((report.novos_nibo, report.novos_asaas), (5, 5))
        self.assertFalse(report.limite_excedido)
        self.assertFalse(report.bloqueado)
        self.assertEqual(report.limite_mensagem, "")

    def test_execucao_real_acima_do_limite_bloqueia_sem_gravar_nada(self):
        with self.assertLogs("services.sync_orchestrator", "WARNING"):
            report = self.run_sync(dry_run=False, limite=4)

        self.assertTrue(report.limite_excedido)
        self.assertTrue(report.bloqueado)
        self.assertIn("bloqueada", report.limite_mensagem)
        self.assertIn("suporte", report.limite_mensagem)
        self.assertIn("linha de comando", report.limite_mensagem)
        self.assertEqual(report.clientes, [])
        self.nibo.create_customer.assert_not_called()
        self.asaas.create_customer.assert_not_called()
        self.assertEqual(len(self.nibo.server), 2)
        self.assertEqual(len(self.asaas.server), 2)
        self.assertEqual(Cliente.objects.count(), 0)
        self.assertEqual(Empresa.objects.count(), 0)
        self.assertTrue(report.to_dict()["bloqueado"])

    def test_bloqueio_tambem_vale_quando_so_um_destino_excede(self):
        self.asaas.server.update({r["doc"]: {"id": f"cus_{r['code']}"} for r in self.registros[:5]})

        with self.assertLogs("services.sync_orchestrator", "WARNING"):
            report = self.run_sync(dry_run=False, limite=4)

        self.assertEqual((report.novos_nibo, report.novos_asaas), (5, 0))
        self.assertTrue(report.bloqueado)
        self.nibo.create_customer.assert_not_called()

    def test_execucao_real_bloqueada_nao_vincula_ids_em_existentes(self):
        Empresa.objects.create(nome_empresa="Já cadastrada", cnpj="11.222.333/0001-81", cnae="")

        with self.assertLogs("services.sync_orchestrator", "WARNING"):
            self.run_sync(dry_run=False, limite=4)

        empresa = Empresa.objects.get()
        self.assertIsNone(empresa.nibo_id)
        self.assertIsNone(empresa.asaas_id)

    def test_dry_run_acima_do_limite_gera_relatorio_com_alerta(self):
        with self.assertLogs("services.sync_orchestrator", "WARNING"):
            report = self.run_sync(dry_run=True, limite=4)

        self.assertTrue(report.limite_excedido)
        self.assertFalse(report.bloqueado)
        self.assertIn("limite de 4 cadastros novos", report.limite_mensagem)
        self.assertIn("linha de comando no servidor", report.limite_mensagem)
        self.assertEqual(len(report.clientes), 8)
        self.assertEqual(report.summary["nibo"][CRIARIA], 6)  # inclui o doc inválido, que o Nibo aceita
        self.assertEqual(report.summary["asaas"][CRIARIA], 5)
        self.assertEqual(Cliente.objects.count(), 0)

    def test_sem_limite_cli_libera_lote_grande(self):
        report = self.run_sync(dry_run=False, limite=None)

        self.assertFalse(report.limite_excedido)
        self.assertFalse(report.bloqueado)
        self.assertEqual(report.summary["nibo"][CRIADO], 6)
        self.assertEqual(report.summary["asaas"][CRIADO], 5)
        self.assertEqual(Cliente.objects.count(), 5)

    def test_comando_cli_nao_passa_limite_ao_orquestrador(self):
        from django.core.management import call_command

        with mock.patch("clientes.management.commands.sync_clientes.SyncOrchestrator") as orchestrator:
            orchestrator.return_value.run.return_value = SyncOrchestrator(
                sync_nibo=False, sync_asaas=False).report
            call_command("sync_clientes", "planilha.xlsx", "--executar", stdout=mock.MagicMock())

        self.assertNotIn("max_external_creates", orchestrator.call_args.kwargs)
        self.assertIsNone(SyncOrchestrator(sync_nibo=False, sync_asaas=False).max_external_creates)
