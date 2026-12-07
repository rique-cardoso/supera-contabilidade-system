from django.test import SimpleTestCase

from services.dominio_parser import parse_dominio_file
from services.tests.helpers import make_xlsx

HEADER = ["Código", "Nome", "CNPJ/CPF", "UF", "E-mail", "Telefone"]


class DeduplicacaoTests(SimpleTestCase):
    def test_mantem_registro_mais_completo_entre_duplicados(self):
        data = make_xlsx([
            HEADER,
            [1, "Empresa A", "11.222.333/0001-81", "", "", ""],
            [2, "Empresa A Completa", "11222333000181", "SP", "a@x.com", "11999998888"],
        ])

        registros, avisos = parse_dominio_file(data)

        self.assertEqual(len(registros), 1)
        self.assertEqual(registros[0]["code"], "2")
        self.assertEqual(registros[0]["name"], "Empresa A Completa")
        self.assertTrue(any("duplicado" in a and "mantido código 2" in a for a in avisos))

    def test_empate_de_completude_mantem_o_primeiro(self):
        data = make_xlsx([
            HEADER,
            [1, "Primeira", "11222333000181", "SP", "", ""],
            [2, "Segunda", "11222333000181", "RJ", "", ""],
        ])

        registros, _ = parse_dominio_file(data)

        self.assertEqual([r["code"] for r in registros], ["1"])

    def test_registros_sem_documento_nao_sao_deduplicados(self):
        data = make_xlsx([
            HEADER,
            [1, "Sem Doc 1", "", "", "", ""],
            [2, "Sem Doc 2", "", "", "", ""],
        ])

        registros, avisos = parse_dominio_file(data)

        self.assertEqual(len(registros), 2)
        self.assertEqual(sum("sem documento" in a for a in avisos), 2)


class MultiplosEmailsTests(SimpleTestCase):
    def _parse_email(self, cell):
        data = make_xlsx([HEADER, [1, "Empresa", "11222333000181", "SP", cell, ""]])
        registros, avisos = parse_dominio_file(data)
        return registros[0], avisos

    def test_separa_principal_e_adicionais(self):
        registro, _ = self._parse_email("a@x.com; b@x.com, c@x.com")

        self.assertEqual(registro["email"], "a@x.com")
        self.assertEqual(registro["additional_emails"], "b@x.com, c@x.com")

    def test_remove_duplicados_ignorando_maiusculas(self):
        registro, _ = self._parse_email("A@X.com; a@x.com b@x.com")

        self.assertEqual(registro["email"], "a@x.com")
        self.assertEqual(registro["additional_emails"], "b@x.com")

    def test_ignora_email_invalido_com_aviso(self):
        registro, avisos = self._parse_email("invalido; ok@x.com")

        self.assertEqual(registro["email"], "ok@x.com")
        self.assertEqual(registro["additional_emails"], "")
        self.assertTrue(any("e-mail inválido ignorado: 'invalido'" in a for a in avisos))

    def test_email_unico(self):
        registro, _ = self._parse_email("unico@x.com")

        self.assertEqual(registro["email"], "unico@x.com")
        self.assertEqual(registro["additional_emails"], "")
