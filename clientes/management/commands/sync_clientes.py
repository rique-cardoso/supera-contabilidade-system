import json

from django.core.exceptions import ImproperlyConfigured
from django.core.management.base import BaseCommand, CommandError

from services.asaas_client import AsaasError
from services.nibo_client import NiboError
from services.sync_orchestrator import SyncOrchestrator


class Command(BaseCommand):
    help = (
        "Sincroniza os clientes de uma planilha do Domínio (.xls/.xlsx) com o banco, "
        "o Nibo e o Asaas. Por padrão roda em dry-run (nada é gravado/enviado); "
        "use --executar para aplicar."
    )

    def add_arguments(self, parser):
        parser.add_argument("caminho_arquivo", help="Caminho do arquivo .xls ou .xlsx")
        parser.add_argument("--db", action="store_true", help="Sincronizar com a base Supera (CPF -> Cliente, CNPJ -> Empresa + Endereço)")
        parser.add_argument("--nibo", action="store_true", help="Sincronizar com o Nibo")
        parser.add_argument("--asaas", action="store_true", help="Sincronizar com o Asaas")
        parser.add_argument(
            "--executar", action="store_true",
            help="Desliga o dry-run: grava no banco e cria clientes nas APIs",
        )
        parser.add_argument(
            "--detalhes", action="store_true",
            help="Lista a ação tomada para cada cliente",
        )
        parser.add_argument("--json", dest="saida_json", help="Grava o relatório completo neste arquivo JSON")

    def handle(self, *args, **opts):
        sync_db, sync_nibo, sync_asaas = opts["db"], opts["nibo"], opts["asaas"]
        if not (sync_db or sync_nibo or sync_asaas):
            sync_db = sync_nibo = sync_asaas = True  # nenhum destino informado = todos
        dry_run = not opts["executar"]

        destinos = ", ".join(d for d, on in (("banco", sync_db), ("Nibo", sync_nibo), ("Asaas", sync_asaas)) if on)
        modo = "DRY-RUN (nada será gravado)" if dry_run else "EXECUÇÃO REAL"
        style = self.style.WARNING if dry_run else self.style.ERROR
        self.stdout.write(style(f"Modo: {modo} | Destinos: {destinos}\n"))

        try:
            orchestrator = SyncOrchestrator(
                sync_db=sync_db, sync_nibo=sync_nibo, sync_asaas=sync_asaas, dry_run=dry_run,
            )
            report = orchestrator.run(opts["caminho_arquivo"])
        except FileNotFoundError:
            raise CommandError(f"Arquivo não encontrado: {opts['caminho_arquivo']}")
        except (ValueError, ImportError, ImproperlyConfigured, NiboError, AsaasError) as exc:
            raise CommandError(str(exc))

        self.stdout.write(self.style.MIGRATE_HEADING("Resumo"))
        self.stdout.write(f"  Registros na planilha: {report.total_registros}")
        self.stdout.write(f"  Clientes processados: {len(report.clientes)}")
        for destino, contagem in report.summary.items():
            partes = " | ".join(f"{acao}: {n}" for acao, n in contagem.items() if n)
            self.stdout.write(f"  {destino:<6} {partes or '-'}")
        self.stdout.write(
            f"  Avisos do parser: {len(report.avisos_parser)} | "
            f"Avisos: {len(report.avisos)} | Erros: {len(report.erros)}"
        )

        if opts["detalhes"] and report.clientes:
            self.stdout.write(self.style.MIGRATE_HEADING("\nClientes"))
            for c in report.clientes:
                self.stdout.write(
                    f"  [{c.code}] {c.doc} {c.name[:40]:<40} "
                    f"db={c.db} nibo={c.nibo} asaas={c.asaas}"
                )
                for msg in c.messages:
                    self.stdout.write(f"      - {msg}")

        if report.avisos_parser:
            self.stdout.write(self.style.MIGRATE_HEADING("\nAvisos do parser"))
            for a in report.avisos_parser:
                self.stdout.write(self.style.WARNING(f"  - {a}"))

        if report.avisos:
            self.stdout.write(self.style.MIGRATE_HEADING("\nAvisos da sincronização"))
            for a in report.avisos:
                self.stdout.write(self.style.WARNING(f"  - {a}"))

        if report.erros:
            self.stdout.write(self.style.MIGRATE_HEADING("\nErros"))
            for e in report.erros:
                self.stdout.write(self.style.ERROR(f"  - {e}"))

        if opts["saida_json"]:
            with open(opts["saida_json"], "w", encoding="utf-8") as fh:
                json.dump(report.to_dict(), fh, ensure_ascii=False, indent=2)
            self.stdout.write(self.style.SUCCESS(f"\nRelatório JSON gravado em {opts['saida_json']}"))

        if dry_run:
            self.stdout.write(self.style.WARNING("\nDry-run concluído. Use --executar para aplicar."))
        else:
            self.stdout.write(self.style.SUCCESS("\nSincronização concluída."))
