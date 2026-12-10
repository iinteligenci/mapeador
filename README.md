# Mapeador — prospecção Vira On

O Mapeador encontra negócios de alimentação no Google Maps, organiza os estabelecimentos e identifica contatos comerciais divulgados publicamente. O fluxo automático atual é dedicado à **Vira On**.

## Fluxo automático

1. Ao ligar a automação, inicia um lote de até **50 envios confirmados**.
2. Pesquisa uma categoria por ciclo em Vila Velha (ou no município definido na configuração), alternando restaurantes, bares, lanchonetes, hamburguerias, pizzarias, cafeterias, padarias, marmitarias, docerias, sorveterias e buffets.
3. Compara os links do Google Maps com o histórico local para não cadastrar novamente o mesmo estabelecimento.
4. Processa um estabelecimento por vez. Consulta a página inicial do site e, no máximo, uma página de contato.
5. Só considera WhatsApp quando encontra um link direto de WhatsApp ou um número explicitamente identificado como WhatsApp em uma fonte pública. Telefone comum do Google Maps permanece como telefone comercial e não é elegível.
6. Gera um rascunho padrão da Vira On sem depender de uma chamada ao Gemini e envia a proposta **somente ao grupo interno Leads**.
7. Ao completar 50 envios registrados, desliga a prospecção e os envios automáticos.

O Mapeador **não envia mensagens aos estabelecimentos**. A mensagem comercial é um rascunho para revisão humana no grupo Leads.

### O que significa “WhatsApp confirmado”

A confirmação significa que o número foi publicado pela própria empresa (ou em sua ficha pública) como contato de WhatsApp, por exemplo em um link `wa.me`, `api.whatsapp.com` ou em um campo explicitamente rotulado como WhatsApp.

Isso confirma a origem pública do contato, não garante que a conta continue ativa ou que pertença ao proprietário. Um telefone comum, sem evidência explícita de WhatsApp, não deve ser tratado como WhatsApp.

## Organização da interface

A navegação principal foi reduzida às quatro áreas do fluxo:

- **Nova prospecção:** busca manual de estabelecimentos.
- **Estabelecimentos:** histórico organizado por categoria, etapa comercial e situação do WhatsApp.
- **Propostas Vira On:** propostas com origem pública de WhatsApp validada.
- **Automação:** liga/desliga o lote, mostra o progresso e permite configurar a pesquisa.

Páginas antigas de 4K, campanhas, distribuidoras e rotas permanecem no código para compatibilidade com dados e fluxos anteriores, mas não fazem parte da navegação principal da automação Vira On.

## Instalação — Windows

1. Instale Python e Git.
2. No PowerShell, execute:

```powershell
git clone https://github.com/iinteligenci/mapeador.git
cd mapeador
py -m venv .venv
.venv\\Scripts\\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements.txt
python -m playwright install chromium
Copy-Item .env.example .env
```

3. Configure no arquivo `.env` as variáveis necessárias:

```dotenv
GEMINI_API_KEY=sua_chave_se_necessaria
GEMINI_MODEL=gemini-3.5-flash-lite
DATABASE_PATH=data/mapeador.sqlite3
WHATSAPP_GROUP_NAME=Leads
WHATSAPP_NOTIFICATIONS=true
WHATSAPP_PROFILE_DIR=data/whatsapp_profile
```

4. Inicie pelo arquivo `iniciar_mapeador.bat` ou execute `py web_app.py`.
5. Abra `http://127.0.0.1:5000`.

Na primeira utilização do WhatsApp Web, pode ser necessário escanear o QR Code. Mantenha o computador, o Mapeador e a sessão do WhatsApp Web ativos enquanto a automação estiver ligada.

## Banco de dados e atualizações

O histórico e o progresso do lote ficam em `data/mapeador.sqlite3`. **Não apague essa pasta nem o arquivo SQLite ao atualizar o código.** Atualizações do repositório não precisam recriar o banco e não devem reiniciar um lote ativo.

No GitHub Desktop: clique em **Fetch origin**, depois **Pull origin**, encerre o Mapeador e abra novamente o arquivo `.bat`.

## Limitações e uso responsável

- A coleta do Google Maps e de sites públicos depende da estrutura das páginas, conexão e limites de acesso. O programa não contorna CAPTCHA, login ou bloqueios.
- Algumas empresas não publicam WhatsApp em seus sites; nesses casos, o Mapeador pula o contato e continua a prospecção.
- O Mapeador não consegue inferir se um número é do dono, gerente ou funcionário sem informação pública explícita.
- O envio ao grupo usa a interface do WhatsApp Web, não uma API oficial. Mudanças na interface, desconexão ou necessidade de autenticação podem interromper os envios.
- A automação não garante que o WhatsApp publicado esteja ativo; a origem explícita é a evidência usada para elegibilidade.
- Respeite a LGPD, os termos das plataformas e pedidos para não receber contato.
