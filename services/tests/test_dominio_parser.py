from django.test import SimpleTestCase

from services.dominio_parser import normalize_header, parse_dominio_file, resolve_header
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
        self.assertEqual(registro["additional_emails"], "b@x.com,c@x.com")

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


class CabecalhoELinhasTests(SimpleTestCase):
    def test_localiza_cabecalho_dinamico_e_ignora_colunas_vazias(self):
        data = make_xlsx([
            ["Relação de Empresas", None, None],
            ["Emitido em 01/12/2026"],
            [],
            ["Código", "Nome", None, "CNPJ/CPF", None, "CEP", "Telefone"],
            [10, "Empresa X", "lixo", "11.222.333/0001-81", "lixo", "01.001-000", "(11) 3333-4444"],
            ["Total de empresas: 1"],
            ["Página 1 de 1"],
        ])

        registros, avisos = parse_dominio_file(data)

        self.assertEqual(len(registros), 1)
        r = registros[0]
        self.assertEqual((r["code"], r["name"], r["doc"], r["doc_type"]), ("10", "Empresa X", "11222333000181", "CNPJ"))
        self.assertEqual((r["cep"], r["phone"]), ("01001000", "1133334444"))
        self.assertFalse(any("não reconhecida" in a for a in avisos))

    def test_so_le_linhas_com_codigo_numerico(self):
        data = make_xlsx([
            HEADER,
            ["Código", "Nome", "CNPJ/CPF", "", "", ""],  # cabeçalho repetido (quebra de página)
            [1.0, "Numérico float", "12345678909", "", "", ""],
            ["002", "Numérico texto", "98765432100", "", "", ""],
            ["A3", "Código alfanumérico", "11222333000181", "", "", ""],
            [None, "Sem código", "22333444000181", "", "", ""],
        ])

        registros, _ = parse_dominio_file(data)

        self.assertEqual([r["code"] for r in registros], ["1", "002"])

    def test_sem_cabecalho_lanca_erro(self):
        with self.assertRaisesMessage(ValueError, "Cabeçalho não encontrado"):
            parse_dominio_file(make_xlsx([["Nome", "CNPJ"], ["X", "1"]]))

    def test_classifica_documento(self):
        data = make_xlsx([
            HEADER,
            [1, "PJ", "11.222.333/0001-81", "", "", ""],
            [2, "PF", "123.456.789-09", "", "", ""],
            [3, "Outro", "12.345", "", "", ""],
        ])

        registros, avisos = parse_dominio_file(data)

        self.assertEqual([(r["doc"], r["doc_type"]) for r in registros],
                         [("11222333000181", "CNPJ"), ("12345678909", "CPF"), ("12345", "OUTRO")])
        self.assertTrue(any("classificado como OUTRO" in a for a in avisos))


class TelefoneTests(SimpleTestCase):
    def _phone(self, cell):
        data = make_xlsx([HEADER, [1, "Empresa", "11222333000181", "SP", "", cell]])
        registros, avisos = parse_dominio_file(data)
        return registros[0]["phone"], avisos

    def test_aceita_10_e_11_digitos(self):
        self.assertEqual(self._phone("(11) 3333-4444")[0], "1133334444")
        self.assertEqual(self._phone("(11) 99999-8888")[0], "11999998888")

    def test_tamanho_invalido_vira_none_com_aviso(self):
        for cell in ("3333-4444", "+55 (11) 99999-8888"):
            with self.subTest(cell=cell):
                phone, avisos = self._phone(cell)
                self.assertIsNone(phone)
                self.assertTrue(any("telefone" in a and "inválido" in a for a in avisos))

    def test_vazio_vira_none_sem_aviso(self):
        phone, avisos = self._phone("")
        self.assertIsNone(phone)
        self.assertFalse(any("telefone" in a for a in avisos))


class CabecalhoDocumentoDominioTests(SimpleTestCase):
    HEADER_REAL = "C.N.P.J./C.P.F./C.E.I./C.A.E.P.F."

    def test_planilha_com_cabecalho_real_do_dominio(self):
        data = make_xlsx([
            ["Código", "Nome", self.HEADER_REAL, "UF"],
            [1, "Empresa PJ", "11.222.333/0001-81", "SP"],
            [2, "Pessoa PF", "123.456.789-09", "RJ"],
        ])

        registros, avisos = parse_dominio_file(data)

        self.assertEqual(
            [(r["code"], r["doc"], r["doc_type"]) for r in registros],
            [("1", "11222333000181", "CNPJ"), ("2", "12345678909", "CPF")],
        )
        self.assertFalse(any("colunas obrigatórias ausentes" in a for a in avisos))
        self.assertFalse(any("não reconhecida" in a for a in avisos))

    def test_normaliza_removendo_pontuacao_e_barras(self):
        self.assertEqual(normalize_header(self.HEADER_REAL), "cnpjcpfceicaepf")

    def test_variacoes_de_cnpj_cpf_mapeiam_para_doc(self):
        variacoes = [
            self.HEADER_REAL,
            "CNPJ", "CPF", "C.N.P.J.", "C.P.F.", "CNPJ/CPF", "CPF/CNPJ",
            "CNPJ / CPF", "C.N.P.J./C.P.F.", "Nº CNPJ", "Número do CNPJ/CPF",
            "Inscrição (CNPJ/CPF)", "CNPJ/CPF/CEI",
        ]
        for header in variacoes:
            with self.subTest(header=header):
                self.assertEqual(resolve_header(header), "doc")

    def test_nao_confunde_outros_cabecalhos_com_doc(self):
        for header in ("Inscrição Estadual", "Inscrição Municipal", "Número", "Código"):
            with self.subTest(header=header):
                self.assertNotEqual(resolve_header(header), "doc")
