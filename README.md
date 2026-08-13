# PNCP Monitor — Solda / Caldeiraria / Pintura Industrial

Robô que monitora o Portal Nacional de Contratações Públicas (PNCP) em
busca de licitações abertas para:

- Soldagem, caldeiraria, montagem industrial/eletromecânica
- Pintura industrial, jateamento, tratamento de superfície
- Fabricação e instalação de guarda-corpo, corrimão, gradil
- Esquadrias metálicas, portas, janelas e portões metálicos

## Como funciona

1. A cada 12 horas (6h e 18h, horário de Brasília), o GitHub Actions
   roda `scripts/notificar_pncp.py`.
2. O script consulta a API pública do PNCP por licitações com prazo
   de proposta ainda aberto, nas modalidades Pregão Eletrônico,
   Dispensa de Licitação e Concorrência Eletrônica.
3. Filtra pelo conteúdo de `palavras_chave.txt` (categorias SERVIÇOS,
   MATERIAIS e EXCLUSÃO).
4. Classifica cada licitação como SERVIÇO ou MATERIAL (usando o
   cadastro oficial de itens do PNCP quando disponível).
5. Envia cada licitação nova como mensagem separada no Telegram, em
   dois blocos: 🔧 Serviços e 📦 Materiais — mostrando órgão, UASG
   (quando aplicável), número da compra, prazo e link de acesso.
6. Guarda o que já foi enviado em `enviados.json` para não repetir.

## Arquivos

| Arquivo | Função |
|---|---|
| `scripts/notificar_pncp.py` | Script principal |
| `palavras_chave.txt` | Lista de termos por categoria |
| `.github/workflows/monitor.yml` | Agendamento no GitHub Actions |
| `enviados.json` | Histórico de licitações já notificadas |
| `requirements.txt` | Dependências Python |

## Configuração necessária (Secrets do repositório)

- `TELEGRAM_BOT_TOKEN`
- `TELEGRAM_CHAT_ID`
