from unittest import mock

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse

from services.sync_orchestrator import ClienteResult, SyncReport

URL = reverse('sincronizar_clientes')
URL_CSV = reverse('exportar_sincronizacao_csv')
XLSX_MIME = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'


def _report(dry_run=True):
    report = SyncReport(dry_run=dry_run, sync_db=True, sync_nibo=True, sync_asaas=True, total_registros=3)
    report.clientes = [
        ClienteResult(code='1', doc='11222333000181', doc_type='CNPJ', name='Ação Ltda',
                      db_model='empresa', db='criaria', nibo='ignorado', asaas='existente',
                      nibo_id='nibo-1', asaas_id='cus_1'),
        ClienteResult(code='2', doc='123', doc_type='OUTRO', name='João', db='ignorado',
                      nibo='criaria', asaas='ignorado'),
        ClienteResult(code='3', doc='12345678909', doc_type='CPF', name='Maria', db_model='cliente',
                      db='criaria', nibo='criaria', asaas='erro'),
    ]
    report.erros = ['Código 3: Asaas: falhou']
    return report


class SincronizarClientesViewTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            email='contabil@supera.com', username='Contábil', password='senha-forte-123')
        self.client.force_login(self.user)

    def _post(self, nome='clientes.xlsx', **campos):
        arquivo = SimpleUploadedFile(nome, b'PK\x03\x04conteudo', content_type=XLSX_MIME)
        return self.client.post(URL, {'arquivo': arquivo, **campos})

    # Acesso / menu -----------------------------------------------------------

    def test_exige_login(self):
        self.client.logout()
        for url in (URL, URL_CSV):
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 302)
                self.assertIn(reverse('login'), response['Location'])

    def test_link_no_menu_principal(self):
        response = self.client.get(URL)
        self.assertContains(response, f'href="{URL}"')
        self.assertContains(response, 'Sincronizar Clientes')

    # Formulário --------------------------------------------------------------

    def test_formulario_com_tres_destinos_e_simulacao_marcados(self):
        response = self.client.get(URL)

        self.assertContains(response, 'exportada do Domínio')
        self.assertContains(response, 'accept=".xls,.xlsx"')
        for nome in ('sync_db', 'sync_nibo', 'sync_asaas', 'dry_run'):
            self.assertContains(response, f'name="{nome}" ')
            self.assertRegex(response.content.decode(), rf'name="{nome}"[^>]*checked')

    @mock.patch('clientes.views.SyncOrchestrator')
    def test_rejeita_extensao_invalida(self, orchestrator):
        for nome in ('clientes.csv', 'clientes.xlsx.pdf', 'planilha'):
            with self.subTest(nome=nome):
                response = self._post(nome, sync_db='on', dry_run='on')
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, 'Extensão inválida')
        orchestrator.assert_not_called()

    @mock.patch('clientes.views.SyncOrchestrator')
    def test_exige_ao_menos_um_destino(self, orchestrator):
        response = self._post(dry_run='on')

        self.assertContains(response, 'Selecione ao menos um sistema de destino')
        orchestrator.assert_not_called()

    @mock.patch('clientes.views.SyncOrchestrator')
    def test_repassa_destinos_e_dry_run_ao_orquestrador(self, orchestrator):
        orchestrator.return_value.run.return_value = _report()

        response = self._post('CLIENTES.XLS', sync_db='on', sync_asaas='on', dry_run='on')

        self.assertRedirects(response, URL)
        orchestrator.assert_called_once_with(
            sync_db=True, sync_nibo=False, sync_asaas=True, dry_run=True, max_external_creates=120)

    @mock.patch('clientes.views.SyncOrchestrator')
    def test_sem_checkbox_de_simulacao_executa_de_verdade(self, orchestrator):
        orchestrator.return_value.run.return_value = _report(dry_run=False)

        self._post(sync_nibo='on')

        self.assertIs(orchestrator.call_args.kwargs['dry_run'], False)

    # Resultado ---------------------------------------------------------------

    @mock.patch('clientes.views.SyncOrchestrator')
    def test_resultado_com_cards_tabela_e_alertas_coloridos(self, orchestrator):
        orchestrator.return_value.run.return_value = _report()

        response = self._post(sync_db='on', sync_nibo='on', sync_asaas='on', dry_run='on')
        response = self.client.get(URL)

        self.assertContains(response, 'sync-card', count=None)
        self.assertContains(response, 'Simulação')
        self.assertContains(response, 'sync-alerta--inativo_nibo')
        self.assertContains(response, 'Inativo no Nibo')
        self.assertContains(response, 'sync-alerta--doc_invalido')
        self.assertContains(response, 'Documento inválido no Asaas')
        self.assertContains(response, 'sync-celula--inativo')
        self.assertContains(response, 'sync-celula--invalido')
        self.assertContains(response, 'sync-linha--erro')
        self.assertContains(response, 'Será criado')
        self.assertEqual(response.context['cards']['inativos_nibo'], 1)
        self.assertEqual(response.context['cards']['docs_invalidos'], 1)
        # Após exibir o relatório, a simulação volta marcada por segurança.
        self.assertTrue(response.context['form']['dry_run'])

    # CSV ---------------------------------------------------------------------

    @mock.patch('clientes.views.SyncOrchestrator')
    def test_csv_em_utf8_sig_com_acentos(self, orchestrator):
        orchestrator.return_value.run.return_value = _report()
        self._post(sync_db='on', sync_nibo='on', sync_asaas='on', dry_run='on')

        response = self.client.get(URL_CSV)

        self.assertEqual(response.status_code, 200)
        self.assertIn('attachment; filename="sincronizacao_clientes_', response['Content-Disposition'])
        self.assertTrue(response.content.startswith(b'\xef\xbb\xbf'))
        texto = response.content.decode('utf-8-sig')
        self.assertNotIn('﻿', texto)  # um único BOM, no início
        self.assertIn('Código;Nome;Documento', texto)
        self.assertIn('Ação Ltda', texto)
        self.assertIn('Inativo no Nibo', texto)
        self.assertIn('Documento inválido no Asaas', texto)
        self.assertIn('Simulação (dry-run)', texto)

    def test_csv_sem_relatorio_redireciona(self):
        response = self.client.get(URL_CSV)
        self.assertRedirects(response, URL)

    def test_botao_exportar_csv_no_resultado(self):
        session = self.client.session
        relatorio = _report().to_dict()
        session['sync_clientes_relatorio'] = {'relatorio': relatorio, 'form': {
            'sync_db': True, 'sync_nibo': True, 'sync_asaas': True, 'dry_run': True}}
        session.save()

        response = self.client.get(URL)

        self.assertContains(response, f'href="{URL_CSV}"')
        self.assertContains(response, 'Exportar CSV')

    # Trava de lotes grandes -----------------------------------------------------

    def test_nota_discreta_sobre_limite_de_120(self):
        response = self.client.get(URL)

        self.assertContains(response, 'sync-intro__limite')
        self.assertContains(response, 'no máximo 120 cadastros novos')
        self.assertNotContains(response, 'sync-banner-limite')

    @mock.patch('clientes.views.SyncOrchestrator')
    def test_execucao_real_bloqueada_exibe_banner_e_nao_salva_relatorio(self, orchestrator):
        report = SyncReport(dry_run=False, sync_db=True, sync_nibo=True, sync_asaas=True,
                            max_external_creates=120, novos_nibo=150, novos_asaas=10,
                            limite_excedido=True, bloqueado=True,
                            limite_mensagem='Sincronização bloqueada: solicite ao suporte.')
        orchestrator.return_value.run.return_value = report

        response = self._post(sync_db='on', sync_nibo='on', sync_asaas='on')

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'sync-banner-limite--bloqueado')
        self.assertContains(response, 'Sincronização bloqueada: solicite ao suporte.')
        self.assertNotIn('sync_clientes_relatorio', self.client.session)
        self.assertTrue(response.context['form']['dry_run'])

    @mock.patch('clientes.views.SyncOrchestrator')
    def test_simulacao_acima_do_limite_exibe_banner_de_alerta(self, orchestrator):
        report = _report()
        report.max_external_creates = 120
        report.limite_excedido = True
        report.limite_mensagem = 'Deve ser executada via linha de comando no servidor.'
        orchestrator.return_value.run.return_value = report

        self._post(sync_db='on', sync_nibo='on', sync_asaas='on', dry_run='on')
        response = self.client.get(URL)

        self.assertContains(response, 'sync-banner-limite')
        self.assertNotContains(response, 'sync-banner-limite--bloqueado')
        self.assertContains(response, 'Limite de 120 cadastros novos na interface web excedido')
        self.assertContains(response, 'Deve ser executada via linha de comando no servidor.')
        self.assertContains(response, 'sync-tabela')
