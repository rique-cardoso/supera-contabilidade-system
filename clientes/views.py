import csv
import io
import json
import re

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ImproperlyConfigured
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_http_methods

from services.asaas_client import AsaasError
from services.nibo_client import NiboError
from services.sync_orchestrator import SyncOrchestrator

from .models import Cliente, Empresa

@login_required
@require_http_methods(["GET"])
def listar_clientes(request):
    """Retorna todos os clientes e suas respectivas empresas vinculadas."""
    clientes = Cliente.objects.all().prefetch_related('empresas').order_by('-data_criacao')
    data = []
    for c in clientes:
        data.append({
            'id': c.id,
            'nome_responsavel': c.nome_responsavel,
            'email': c.email,
            'cpf': c.cpf,
            'telefone': c.telefone,
            'data_criacao': c.data_criacao.strftime('%b %d, %Y, %I:%M %p'), # Formato igual ao seu Figma
            'empresas': [{'id': e.id, 'nome_empresa': e.nome_empresa} for e in c.empresas.all()]
        })
    return JsonResponse({'clientes': data})


@login_required
@require_http_methods(["POST", "PUT"])
def salvar_cliente(request, cliente_id=None):
    try:
        data = json.loads(request.body)
        
        # Validação Backend do CPF
        cpf_str = data.get('cpf', '')
        cpf_numeros = re.sub(r'\D', '', cpf_str) # Extrai apenas os números
        if len(cpf_numeros) != 11:
            return JsonResponse({'erro': 'O CPF deve conter exatamente 11 números.'}, status=400)

        if cliente_id:
            cliente = get_object_or_404(Cliente, id=cliente_id)
        else:
            cliente = Cliente()

        cliente.nome_responsavel = data.get('nome_responsavel')
        cliente.telefone = data.get('telefone')
        cliente.email = data.get('email')
        cliente.cpf = cpf_str # Salva com a máscara perfeitamente formatada
        cliente.save()

        empresas_ids = data.get('empresas', [])
        if empresas_ids:
            Empresa.objects.filter(id__in=empresas_ids).update(cliente=cliente)

        return JsonResponse({'id': cliente.id, 'mensagem': 'Cliente salvo com sucesso'})
    except Exception as e:
        return JsonResponse({'erro': str(e)}, status=400)

@login_required
@require_http_methods(["GET"])
def listar_empresas(request):
    """Retorna todas as empresas, o nome do cliente e os dados de endereço associados."""
    # O uso do select_related('endereco') evita múltiplas consultas pesadas ao banco (N+1)
    empresas = Empresa.objects.select_related('cliente', 'endereco').all().order_by('-data_criacao')
    data = []
    for e in empresas:
        # Verifica se a empresa possui um endereço cadastrado na relação OneToOne
        has_endereco = hasattr(e, 'endereco') and e.endereco is not None
        
        data.append({
            'id': e.id,
            'nome_empresa': e.nome_empresa,
            'cnpj': e.cnpj,
            'cnae': e.cnae,
            'cliente_id': e.cliente.id if e.cliente else None,
            'cliente_nome': e.cliente.nome_responsavel if e.cliente else '',
            'data_criacao': e.data_criacao.strftime('%b %d, %Y, %I:%M %p'),
            'endereco': {
                'logradouro': e.endereco.logradouro,
                'numero': e.endereco.numero,
                'complemento': e.endereco.complemento,
                'bairro': e.endereco.bairro,
                'cidade': e.endereco.cidade,
                'estado': e.endereco.estado,
                'cep': e.endereco.cep,
            } if has_endereco else None
        })
    return JsonResponse({'empresas': data})

@login_required
@require_http_methods(["POST", "PUT"])
def salvar_empresa(request, empresa_id=None):
    """Cria ou edita uma Empresa tratando o relacionamento opcional de Endereço."""
    try:
        data = json.loads(request.body)
        
        cnpj_str = data.get('cnpj', '')
        cnae_str = data.get('cnae', '')
        
        if len(re.sub(r'\D', '', cnpj_str)) != 14:
            return JsonResponse({'erro': 'O CNPJ deve conter exatamente 14 números.'}, status=400)
            
        if len(re.sub(r'\D', '', cnae_str)) != 7:
            return JsonResponse({'erro': 'O CNAE deve conter exatamente 7 números.'}, status=400)

        cliente_id = data.get('cliente_id')
        if not cliente_id:
            return JsonResponse({'erro': 'Vincular a um Cliente é obrigatório'}, status=400)

        cliente = get_object_or_404(Cliente, id=cliente_id)

        if empresa_id:
            empresa = get_object_or_404(Empresa, id=empresa_id)
        else:
            empresa = Empresa()

        empresa.nome_empresa = data.get('nome_empresa')
        empresa.cnpj = cnpj_str
        empresa.cnae = cnae_str
        empresa.cliente = cliente
        empresa.save()

        # --- PROCESSAMENTO DO ENDEREÇO (OPCIONAL) ---
        endereco_data = data.get('endereco')
        
        if endereco_data:
            # Validação Backend de Segurança para o CEP do endereço
            cep_str = endereco_data.get('cep', '')
            if len(re.sub(r'\D', '', cep_str)) != 8:
                return JsonResponse({'erro': 'O CEP do endereço deve conter exatamente 8 números.'}, status=400)
            
            # Utiliza o método update_or_create para gerenciar o vínculo OneToOne de forma nativa
            from .models import EnderecoEmpresa
            EnderecoEmpresa.objects.update_or_create(
                empresa=empresa,
                defaults={
                    'logradouro': endereco_data.get('logradouro'),
                    'numero': endereco_data.get('numero'),
                    'complemento': endereco_data.get('complemento'),
                    'bairro': endereco_data.get('bairro'),
                    'cidade': endereco_data.get('cidade'),
                    'estado': endereco_data.get('estado'),
                    'cep': cep_str
                }
            )
        else:
            # Se a requisição veio sem endereço e a empresa já existia, removemos qualquer registro antigo
            # Isso possibilita que o usuário apague o endereço de uma empresa na edição se assim desejar
            from .models import EnderecoEmpresa
            EnderecoEmpresa.objects.filter(empresa=empresa).delete()

        return JsonResponse({'id': empresa.id, 'mensagem': 'Empresa salva com sucesso'})
    except Exception as e:
        return JsonResponse({'erro': str(e)}, status=400)

# ---------------------------------------------------------------------------
# Sincronização de clientes (planilha Domínio -> Supera / Nibo / Asaas)
# ---------------------------------------------------------------------------

SYNC_EXTENSOES = ('.xls', '.xlsx')
SYNC_TAMANHO_MAX = 10 * 1024 * 1024  # 10 MB
SYNC_SESSION_KEY = 'sync_clientes_relatorio'
# Trava de lotes grandes: acima disso por destino (Nibo/Asaas), a execução real só via CLI.
SYNC_MAX_CRIACOES_EXTERNAS = 120

SYNC_STATUS_LABELS = {
    'criado': 'Criado',
    'criaria': 'Será criado',
    'existente': 'Já existe',
    'ignorado': 'Ignorado',
    'erro': 'Erro',
    'desativado': '—',
}


ALERTA_INATIVO_NIBO = 'inativo_nibo'
ALERTA_DOC_INVALIDO = 'doc_invalido'
ALERTA_ERRO = 'erro'


def _sync_linhas(relatorio):
    """Converte o relatório (dict) em linhas prontas para a tabela/CSV, com alertas tipados."""
    linhas = []
    for c in relatorio['clientes']:
        alertas = []
        if c['nibo'] == 'ignorado':
            alertas.append({'tipo': ALERTA_INATIVO_NIBO, 'texto': 'Inativo no Nibo'})
        if c['doc_type'] == 'OUTRO':
            texto = 'Documento inválido no Asaas' if c['asaas'] == 'ignorado' else 'Documento inválido'
            alertas.append({'tipo': ALERTA_DOC_INVALIDO, 'texto': texto})
        if 'erro' in (c['db'], c['nibo'], c['asaas']):
            alertas.append({'tipo': ALERTA_ERRO, 'texto': 'Erro'})
        tipos = {a['tipo'] for a in alertas}
        linhas.append({
            **c,
            'db_label': SYNC_STATUS_LABELS.get(c['db'], c['db']),
            'nibo_label': SYNC_STATUS_LABELS.get(c['nibo'], c['nibo']),
            'asaas_label': SYNC_STATUS_LABELS.get(c['asaas'], c['asaas']),
            'alertas': alertas,
            'alerta_inativo_nibo': ALERTA_INATIVO_NIBO in tipos,
            'alerta_doc_invalido': ALERTA_DOC_INVALIDO in tipos,
            'alerta_erro': ALERTA_ERRO in tipos,
        })
    return linhas


def _sync_cards(relatorio, linhas):
    destinos = [
        ('db', 'Supera', relatorio['sync_db']),
        ('nibo', 'Nibo', relatorio['sync_nibo']),
        ('asaas', 'Asaas', relatorio['sync_asaas']),
    ]
    acao_criacao = 'criaria' if relatorio['dry_run'] else 'criado'
    cards = []
    for chave, nome, ativo in destinos:
        if not ativo:
            continue
        contagem = relatorio['summary'].get(chave, {})
        cards.append({
            'nome': nome,
            'criados': contagem.get(acao_criacao, 0),
            'existentes': contagem.get('existente', 0),
            'ignorados': contagem.get('ignorado', 0),
            'erros': contagem.get('erro', 0),
        })
    return {
        'destinos': cards,
        'total_registros': relatorio['total_registros'],
        'processados': len(relatorio['clientes']),
        'inativos_nibo': sum(1 for l in linhas if l['alerta_inativo_nibo']),
        'docs_invalidos': sum(1 for l in linhas if l['alerta_doc_invalido']),
        'erros': len(relatorio['erros']),
    }


@login_required
@require_http_methods(["GET", "POST"])
def sincronizar_clientes(request):
    form = {'sync_db': True, 'sync_nibo': True, 'sync_asaas': True, 'dry_run': True}
    relatorio = None

    if request.method == 'POST':
        form = {
            'sync_db': 'sync_db' in request.POST,
            'sync_nibo': 'sync_nibo' in request.POST,
            'sync_asaas': 'sync_asaas' in request.POST,
            'dry_run': 'dry_run' in request.POST,
        }
        arquivo = request.FILES.get('arquivo')
        erro = None
        if not arquivo:
            erro = 'Selecione uma planilha .xls ou .xlsx.'
        elif not arquivo.name.lower().endswith(SYNC_EXTENSOES):
            erro = f'Extensão inválida em "{arquivo.name}". Envie um arquivo .xls ou .xlsx.'
        elif arquivo.size > SYNC_TAMANHO_MAX:
            erro = 'Arquivo maior que 10 MB.'
        elif not (form['sync_db'] or form['sync_nibo'] or form['sync_asaas']):
            erro = 'Selecione ao menos um sistema de destino.'

        if erro is None:
            try:
                orchestrator = SyncOrchestrator(
                    sync_db=form['sync_db'],
                    sync_nibo=form['sync_nibo'],
                    sync_asaas=form['sync_asaas'],
                    dry_run=form['dry_run'],
                    max_external_creates=SYNC_MAX_CRIACOES_EXTERNAS,
                )
                relatorio = orchestrator.run(arquivo, filename=arquivo.name).to_dict()
                relatorio['arquivo'] = arquivo.name
            except (ValueError, ImportError, ImproperlyConfigured, NiboError, AsaasError) as exc:
                erro = str(exc)

        if erro is None and relatorio.get('bloqueado'):
            # Nada foi gravado: mostra o banner de bloqueio sem substituir o último relatório salvo.
            contexto = {
                'form': {**form, 'dry_run': True},
                'relatorio': None,
                'bloqueio': relatorio,
                'limite_criacoes': SYNC_MAX_CRIACOES_EXTERNAS,
            }
            return render(request, 'sincronizar_clientes.html', contexto)

        if erro:
            messages.error(request, erro)
        else:
            # Post/Redirect/Get: o relatório fica na sessão para exibição e exportação CSV.
            request.session[SYNC_SESSION_KEY] = {'relatorio': relatorio, 'form': form}
            if form['dry_run']:
                messages.warning(request, 'Simulação concluída: nada foi gravado no banco nem enviado às APIs.')
            else:
                messages.success(request, 'Sincronização concluída.')
            return redirect('sincronizar_clientes')
    else:
        salvo = request.session.get(SYNC_SESSION_KEY)
        if salvo:
            relatorio = salvo['relatorio']
            # Mantém os destinos escolhidos, mas a simulação volta sempre marcada por segurança.
            form = {**salvo['form'], 'dry_run': True}

    contexto = {'form': form, 'relatorio': relatorio, 'limite_criacoes': SYNC_MAX_CRIACOES_EXTERNAS}
    if relatorio:
        linhas = _sync_linhas(relatorio)
        contexto.update(linhas=linhas, cards=_sync_cards(relatorio, linhas))
    return render(request, 'sincronizar_clientes.html', contexto)


@login_required
@require_http_methods(["GET"])
def exportar_sincronizacao_csv(request):
    salvo = request.session.get(SYNC_SESSION_KEY)
    if not salvo:
        messages.error(request, 'Nenhum relatório de sincronização para exportar.')
        return redirect('sincronizar_clientes')
    relatorio = salvo['relatorio']

    nome = f"sincronizacao_clientes_{timezone.localtime():%Y%m%d_%H%M}.csv"

    # Monta em memória e codifica em utf-8-sig (UTF-8 com BOM): o Excel só reconhece
    # acentos em CSV UTF-8 quando o BOM está presente.
    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter=';')
    writer.writerow([
        'Código', 'Nome', 'Documento', 'Tipo', 'Supera', 'Tabela Supera', 'Nibo', 'Asaas',
        'Nibo ID', 'Asaas ID', 'Alertas', 'Mensagens',
    ])
    for l in _sync_linhas(relatorio):
        writer.writerow([
            l['code'], l['name'], l['doc'], l['doc_type'],
            l['db_label'], l.get('db_model', ''), l['nibo_label'], l['asaas_label'],
            l['nibo_id'] or '', l['asaas_id'] or '',
            ' | '.join(a['texto'] for a in l['alertas']), ' | '.join(l['messages']),
        ])
    writer.writerow([])
    writer.writerow(['Arquivo', relatorio.get('arquivo', '')])
    writer.writerow(['Modo', 'Simulação (dry-run)' if relatorio['dry_run'] else 'Execução real'])
    for a in relatorio['avisos_parser']:
        writer.writerow(['Aviso do parser', a])
    for a in relatorio['avisos']:
        writer.writerow(['Aviso', a])
    for e in relatorio['erros']:
        writer.writerow(['Erro', e])

    response = HttpResponse(buffer.getvalue().encode('utf-8-sig'), content_type='text/csv; charset=utf-8')
    response['Content-Disposition'] = f'attachment; filename="{nome}"'
    return response
