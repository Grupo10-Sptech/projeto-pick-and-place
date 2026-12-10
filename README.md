# Projeto Pick-and-Place

## Executar o projeto

Requisitos: Node.js 20.19+ ou 22.12+, Python e Docker Desktop instalado. O comando de desenvolvimento tenta iniciar o Docker Desktop se ele estiver fechado.

Na pasta do projeto, instale as dependências uma única vez:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
npm install
```

Inicie tudo com:

```powershell
npm run dev
```

O comando inicia Mosquitto e InfluxDB em containers Docker, a API/simulador Python, o consumidor MQTT e o Vite. Na primeira execução, o Docker baixa as imagens dos serviços. Deixe o terminal aberto; `Ctrl+C` encerra os processos e os containers, preservando os dados do InfluxDB.

Ao iniciar, o navegador abre a tela de login. Crie uma conta com nome, e-mail, senha e cargo; Produção acessa o Monitoramento da Máquina, Analista acessa o Histórico de Incidentes e Gerência acessa o Painel Gerencial. As contas ficam salvas localmente em SQLite e as senhas são armazenadas com hash.

O projeto cria automaticamente estas três contas locais de demonstração:

| Nome | E-mail | Senha | Cargo |
|---|---|---|---|
| Marcos | `marcos@vibradata.com` | `marcos123` | Produção |
| Matheus | `matheus@vibradata.com` | `matheus123` | Analista |
| Cintia | `cintia@vibradata.com` | `cintia123` | Gerência |

Essas credenciais são fixas e fracas, apenas para desenvolvimento local. Não exponha o servidor nem reutilize essas contas em produção. O cadastro de novas contas de Gerência continua restrito; para autorizar outros e-mails, configure `MANAGEMENT_EMAILS` com uma lista separada por vírgulas. No PowerShell:

```powershell
$env:MANAGEMENT_EMAILS = "gerencia@exemplo.com"
npm run dev
```

Abra o endereço mostrado pelo Vite (por padrão, `http://localhost:5173/`). Após o login, cada cargo é direcionado à sua dashboard:

- Dashboard: `http://localhost:5173/`
- Histórico de incidentes: `http://localhost:5173/historico.html`
- Painel gerencial: `http://localhost:5173/gerencial.html`

O Painel Gerencial atualiza automaticamente os indicadores e gráficos a cada 10 segundos; trocar o período selecionado consulta os dados imediatamente.

No Histórico de Incidentes, o botão **Baixar relatório** baixa `incidentes.xlsx` com os incidentes do mês vigente, incluindo data, máquina, temperatura, vibração e indicação de incidente combinado.

O Vite atualiza a página automaticamente quando os arquivos da interface são alterados. Para encerrar todos os processos, pressione `Ctrl+C` no terminal.

## Serviços locais

O ambiente de desenvolvimento usa um token e uma senha locais definidos para a configuração Docker. Eles são apenas para desenvolvimento: não reutilize esses valores em produção. As portas do InfluxDB e Mosquitto são vinculadas ao computador local. O broker Mosquitto do projeto usa a porta 1884 para evitar conflito com instalações locais que já usem a porta padrão 1883. O Vite encaminha solicitações `/api` para o backend Python na porta 8000.

Os dados do InfluxDB ficam em volumes Docker e são preservados ao encerrar `npm run dev`. Para reiniciar os serviços sem apagar esses dados, execute novamente `npm run dev`.

Incidentes novos são gravados diretamente no InfluxDB pelo consumidor MQTT. Histórico, contadores e indicadores também são consultados no banco; o simulador não cria nem atualiza `data/incidents.json`. Se esse arquivo existir de uma execução anterior, ele permanece como arquivo legado e não é mais utilizado.

Por padrão, `npm run dev` usa o InfluxDB local para o histórico, os alertas e o painel gerencial; assim, o modo de demonstração não depende de credenciais AWS. Para consultar os incidentes publicados no S3, configure `INCIDENT_DATA_SOURCE=athena` no `.env`, com credenciais AWS, tabela Gold e `ATHENA_OUTPUT` válidos. Os incidentes só aparecem depois de os jobs Glue processarem o lote até Gold. O backend mantém os resultados dessas consultas em cache por 10 segundos no desenvolvimento.

Na implantação AWS, os triggers Glue processam telemetria e incidentes a cada 10 minutos; o trigger Gold de incidentes é executado após o Bronze→Silver concluir com sucesso. O job de telemetria registra no Glue Data Catalog as partições Silver que acabou de gravar, permitindo que o Athena consulte os novos arquivos Parquet sem reparo manual. Esses jobs recorrentes geram custos AWS; se os triggers forem desativados, novos arquivos permanecem no S3 Bronze até o próximo processamento.

Os indicadores de produção e os gráficos recentes usam a mesma fonte de leituras no InfluxDB. A falha na consulta de paradas não bloqueia a atualização dos sensores; nesse caso, a contagem de paradas é exibida como indisponível e o erro fica registrado no log do backend.

O consumidor MQTT local grava no InfluxDB, mas não envia os mesmos dados diretamente ao S3 por padrão. Para habilitar também esse envio, configure `START_AWS_MQTT_TO_INFLUX=true`. A ingestão Azure→S3 é separada e só inicia quando as duas connection strings Azure necessárias estão configuradas.

### Dados de demonstração das máquinas

O projeto simula 10 máquinas, cada uma com leituras independentes de temperatura e vibração sincronizadas no mesmo instante. Ao iniciar com o bucket vazio, o backend carrega sete dias de leituras a cada cinco minutos e gera aleatoriamente de um a cinco incidentes por dia, distribuídos entre máquinas e sensores. A simulação ao vivo segue a mesma regra: pelo menos um e no máximo cinco incidentes por dia no conjunto das máquinas. Incidentes ao vivo exigem cinco leituras anormais consecutivas.

Para apagar e recriar os dados de demonstração, encerre `npm run dev` e execute:

```powershell
npm run reset:demo
npm run dev
```

Esse comando apaga as medidas `sensor_reading` e `sensor_incident` do bucket local `sensores` e as substitui por sete dias de dados gerados aleatoriamente. O banco SQLite de usuários e sessões não é alterado.

## Gerar os arquivos de produção

```powershell
npm run build
npm run preview
```
