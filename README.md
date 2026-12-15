# O Jornal da Manhã (jornal-diario)

Jornal automático diário: todo dia de manhã, um workflow do GitHub Actions
lê feeds RSS de notícias, o Gemini escolhe, traduz e resume as mais
importantes em português, e uma primeira página de jornal com fotos é
publicada num link fixo.

**Edição do dia:** https://rbsaless.github.io/jornal-diario/

## Como funciona

1. O GitHub Actions roda `gerar_jornal.py` no horário agendado
   (`.github/workflows/jornal.yml`, com botão "Run workflow" para testar).
2. O script lê as fontes configuradas em `fontes.json` (entre elas CNN
   Brasil, ge, Fox News, Reuters, Al Jazeera, Space.com, NASA e Wired),
   com página alternativa ("plano B") quando o RSS de uma fonte falha.
3. O Gemini seleciona e resume as notícias seguindo a orientação editorial
   definida em `fontes.json`.
4. O resultado é gerado em `docs/index.html`, publicado via GitHub Pages,
   e as edições antigas ficam arquivadas em `docs/edicoes/`.
5. Se o Gemini ou todas as fontes falharem, a edição anterior continua no ar.

## Tecnologias

- Python 3.12, só biblioteca padrão (sem dependências para instalar)
- GitHub Actions (agendamento e publicação) e GitHub Pages (hospedagem)
- API do Gemini para seleção, tradução e resumo das notícias
- Feeds RSS como fonte de dados

## Como rodar a sua própria cópia

1. Crie uma chave gratuita do Gemini em https://aistudio.google.com/apikey
2. Crie um repositório público e suba os arquivos, incluindo a pasta
   `.github`.
3. Em *Settings > Secrets and variables > Actions*, crie o segredo
   `GEMINI_API_KEY` com a sua chave.
4. Em *Settings > Pages*, escolha *Deploy from a branch*, branch `main`,
   pasta `/docs`.
5. Teste em *Actions > Jornal diário > Run workflow*. Seu jornal fica em
   `https://SEU-USUARIO.github.io/SEU-REPOSITORIO/`.

Para mudar fontes e tamanho da edição, edite `fontes.json` (total de itens,
janela de horas recentes e a lista de feeds).
