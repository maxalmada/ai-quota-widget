# AI Quotas Widget

Widget flutuante para Windows 11 que mostra o consumo, o tempo até a renovação e as contas disponíveis de cada provedor de IA. O projeto nasceu para acompanhar várias contas do mesmo provedor sem alternar perfis do navegador só para consultar a cota.

![Painel expandido e cápsula do AI Quotas Widget com contas fictícias](docs/widget-demo.png)

## Instalação

Requisitos: Windows 11, Microsoft Edge WebView2 Runtime e Python 3.11 ou posterior. No PowerShell, na pasta do repositório:

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

Se você usa outra versão do Python, ajuste `-3.11` para a versão instalada. Depois de configurar as fontes, abra `iniciar-widget.vbs`. Para ver mensagens do terminal, use `iniciar-debug.bat`. Para iniciar automaticamente junto com o Windows, ative **Iniciar com o Windows** no menu de opções do widget ou no ícone da bandeja.

## Provedores integrados

Crie `%USERPROFILE%\.ai-quota-widget\config.json` e inclua em `enabled_providers` apenas os provedores que quer consultar. Exemplo:

```json
{"enabled_providers": ["codex", "antigravity", "claude", "opencode"]}
```

| ID | Integração | Pré-requisito |
| --- | --- | --- |
| `codex` | ChatGPT / Codex, com vários perfis simultâneos | Codex CLI com login por conta ChatGPT e credencial armazenada em arquivo. O widget também detecta perfis Codex do T3 Code. |
| `antigravity` | Gemini AI Pro / Plus via Antigravity | Perfis Antigravity autenticados no T3 Code. Contas Pro exibem as janelas de 5h e semanal; contas Plus exibem a janela semanal. Opcionalmente, informe `antigravity_oauth` (`client_id` e `client_secret`) no `config.json` local (ou via variáveis de ambiente `ANTIGRAVITY_OAUTH_CLIENT_ID` e `ANTIGRAVITY_OAUTH_CLIENT_SECRET`) para renovar tokens expirados em memória sem reabrir a conta no T3. |
| `claude` | Claude Code | Login local do Claude Code com credenciais OAuth em arquivo. |
| `opencode` | OpenCode Go | Conta Go configurada no OpenCode, com credencial disponível no banco local. |

No Codex, **Conectar** usa o login do Codex CLI com um diretório temporário. Abra o link no perfil do navegador que corresponde à conta desejada. Contas Business do mesmo workspace aparecem separadas pelo par workspace e usuário. A ação **Usar no Codex** troca a autenticação local do CLI e guarda um backup da anterior. Se o CLI estiver usando um diretório de autenticação próprio, inicie o widget com a mesma variável `CODEX_HOME`.

## Adicionar outro provedor

Qualquer provedor pode aparecer no painel quando você fornece as cotas em um arquivo JSON. Preencha o arquivo à mão ou atualize-o com uma integração que consulte a API ou o CLI do provedor. As integrações podem exportar várias contas e escolher os nomes de até duas janelas, como **Diário** e **Mensal**.

Para experimentar sem usar contas reais, execute estes comandos em uma sessão do PowerShell com o widget fechado:

```powershell
$env:AI_QUOTA_WIDGET_HOME = Join-Path $env:LOCALAPPDATA 'AIQuotasDemo'
New-Item -ItemType Directory -Path $env:AI_QUOTA_WIDGET_HOME -Force
Copy-Item examples/config.example.json (Join-Path $env:AI_QUOTA_WIDGET_HOME 'config.json')
Copy-Item examples/usage.example.json $env:AI_QUOTA_WIDGET_HOME
.\.venv\Scripts\python.exe app.py
```

O widget lê a fonte na atualização automática ou ao clicar em **Atualizar**. A configuração fica em `AI_QUOTA_WIDGET_HOME` quando essa variável está definida. Uma sessão nova do PowerShell volta a usar o diretório padrão.

Veja o [formato da configuração](examples/config.example.json) e o [exemplo de dados](examples/usage.example.json). Use um ID estável por conta e envie `used_percent` de 0 a 100. A segunda janela é opcional. Para exibir a renovação, informe `reset_at` no formato ISO 8601 com fuso horário. Quando a hora passa, a leitura fica desatualizada até chegar um valor novo. Um produtor também pode marcar uma leitura antiga com `"stale": true`. Grave a atualização em um arquivo temporário e substitua o arquivo de destino de uma vez para evitar leituras parciais.

## Dados locais

O widget guarda configurações, cache, logs e perfis Codex em `%USERPROFILE%\.ai-quota-widget`. As integrações nativas consultam os respectivos provedores e algumas dependem de endpoints e formatos internos, que podem mudar. O Codex pode renovar e gravar tokens no perfil usado. A fonte JSON personalizada só precisa de nomes, porcentagens e horários. Mantenha chaves, cookies e tokens no processo que gera o arquivo.

## Licença

[MIT](LICENSE). Ícones selecionados do conjunto Outline de Sergio Banhos, distribuídos sob a mesma licença.
