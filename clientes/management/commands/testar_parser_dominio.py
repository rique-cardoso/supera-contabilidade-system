import json
from collections import Counter

from django.core.management.base import BaseCommand, CommandError

from services.dominio_parser import parse_dominio_file


class Command(BaseCommand):
    help = (
        "Valida localmente uma planilha do Domínio (.xls/.xlsx) usando "
        "services.dominio_parser, sem gravar nada no banco."
    )

    def add_arguments(self, parser):
        parser.add_argument("caminho_arquivo", help="Caminho do arquivo .xls ou .xlsx")
        parser.add_argument(
            "--limite", type=int, default=5,
            help="Quantidade de registros exibidos como amostra (padrão: 5, 0 = todos)",
        )
        parser.add_argument(
            "--json", dest="saida_json",
            help="Grava todos os registros e avisos neste arquivo JSON",
        )

    def handle(self, *args, **opts):
        try:
            registros, avisos = parse_dominio_file(opts["caminho_arquivo"])
        except FileNotFoundError:
            raise CommandError(f"Arquivo não encontrado: {opts['caminho_arquivo']}")
        except (ValueError, ImportError) as exc:
            raise CommandError(str(exc))

        tipos = Counter(r["doc_type"] for r in registros)
        sem_email = sum(1 for r in registros if not r["email"])
        sem_fone = sum(1 for r in registros if not r["phone"])

        self.stdout.write(self.style.MIGRATE_HEADING("Resumo"))
        self.stdout.write(f"  Registros: {len(registros)}")
        self.stdout.write(
            f"  CNPJ: {tipos.get('CNPJ', 0)} | CPF: {tipos.get('CPF', 0)} | OUTRO: {tipos.get('OUTRO', 0)}"
        )
        self.stdout.write(f"  Sem e-mail: {sem_email} | Sem telefone: {sem_fone}")
        self.stdout.write(f"  Avisos: {len(avisos)}")

        limite = opts["limite"]
        amostra = registros if limite == 0 else registros[:limite]
        if amostra:
            self.stdout.write(self.style.MIGRATE_HEADING(f"\nAmostra ({len(amostra)} registros)"))
            for r in amostra:
                self.stdout.write(json.dumps(r, ensure_ascii=False, indent=2))

        if avisos:
            self.stdout.write(self.style.MIGRATE_HEADING("\nAvisos"))
            for a in avisos:
                self.stdout.write(self.style.WARNING(f"  - {a}"))

        if opts["saida_json"]:
            with open(opts["saida_json"], "w", encoding="utf-8") as fh:
                json.dump({"registros": registros, "avisos": avisos}, fh, ensure_ascii=False, indent=2)
            self.stdout.write(self.style.SUCCESS(f"\nJSON gravado em {opts['saida_json']}"))

        self.stdout.write(self.style.SUCCESS("\nParser executado com sucesso."))
