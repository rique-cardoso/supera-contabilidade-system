from django.db import models

# Create your models here.
class Cliente(models.Model):
    nome_responsavel = models.CharField(max_length=100)
    telefone = models.CharField(max_length=20)
    email = models.EmailField()
    cpf = models.CharField(max_length=14, unique=True)
    data_criacao = models.DateTimeField(auto_now_add=True)

    # IDs de integração com sistemas externos
    asaas_id = models.CharField(max_length=100, blank=True, null=True, db_index=True)
    nibo_id = models.CharField(max_length=100, blank=True, null=True, db_index=True)

    class Meta:
        verbose_name = "Cliente"
        verbose_name_plural = "Clientes"
        ordering = ['-data_criacao']
    
    def __str__(self):
        return self.nome_responsavel
    
class Empresa(models.Model):
    # Opcional apenas para empresas importadas da planilha do Domínio, que não
    # trazem o responsável. O cadastro manual (salvar_empresa) continua exigindo.
    cliente = models.ForeignKey(
        Cliente,
        on_delete=models.CASCADE,
        related_name='empresas',
        null=True,
        blank=True,
    )

    nome_empresa = models.CharField(max_length=255)
    cnpj = models.CharField(max_length=18, unique=True)
    cnae = models.CharField(max_length=10, blank=True)
    data_criacao = models.DateTimeField(auto_now_add=True)

    # IDs de integração com sistemas externos (cliente PJ no Nibo/Asaas)
    asaas_id = models.CharField(max_length=100, blank=True, null=True, db_index=True)
    nibo_id = models.CharField(max_length=100, blank=True, null=True, db_index=True)

    class Meta:
        verbose_name = "Empresa"
        verbose_name_plural = "Empresas"
        ordering = ['-data_criacao']
    
    def __str__(self):
        return self.nome_empresa

class EnderecoEmpresa(models.Model):
    empresa = models.OneToOneField(
        Empresa,
        on_delete=models.CASCADE,
        related_name='endereco'
    )

    logradouro = models.CharField(max_length=255)
    numero = models.CharField(max_length=10)
    complemento = models.CharField(max_length=100, blank=True, null=True)
    bairro = models.CharField(max_length=100)
    cidade = models.CharField(max_length=100)
    estado = models.CharField(max_length=2)
    cep = models.CharField(max_length=9)

    class Meta:
        verbose_name = "Endereço da Empresa"
        verbose_name_plural = "Endreços das Empresas"
    
    def __str__(self):
        return f"{self.logradouro}, {self.numero}, {self.cidade}"