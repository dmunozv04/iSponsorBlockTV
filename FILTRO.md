# Filtro de IA para o YouTube na TV

Pula na TV os vídeos com o selo de IA do próprio YouTube, de canais bloqueados ou da
lista comunitária [AiSList](https://github.com/Override92/AiSList) (CC BY-NC 4.0).

```bash
./filtro.sh instalar        # cria o .venv; só precisa repetir se mudarem as dependências
./filtro.sh testar LINK     # mostra a decisão para um vídeo, sem TV
./filtro.sh bloquear LINK      # bloqueia o canal do vídeo, sem reiniciar (permitir faz o contrário)
./filtro.sh parear          # pede o código: YouTube na TV > Configurações > Vincular com código da TV
./filtro.sh rodar           # Ctrl+C para parar; --debug mostra tudo
./filtro.sh servico         # opcional: roda sozinho via systemd
```

O código é instalado em modo editável: depois de alterar um arquivo, basta reiniciar.

Para usar com o painel `mikrotik-kid-control`, instale com a pasta de dados dentro do `data/`
dele, o único lugar em que o painel pode gravar. O caminho fica guardado em `.filtro-dados`:

```bash
FILTRO_DADOS=~/mikrotik-kid-control/data/filtro-tv ./filtro.sh instalar
```

## Arquivos em `dados/filtro/`

São relidos sozinhos, sem reiniciar.

| Arquivo | Para quê |
|---|---|
| `filtro.json` | Configuração (abaixo) |
| `bloqueados/` | Qualquer arquivo com IDs `UC...`, inclusive o JSON do MacroDroid |
| `permitidos.txt` | Canais confiáveis: não são bloqueados e servem de substitutos quando um vídeo é pulado (canal sorteado, sem repetir até passar por todos). Sem eles, toca a sugestão do YouTube. Vídeos deles com selo de IA ainda são pulados |
| `canais_com_selo.json` | Canais em que o filtro já viu o selo |
| `estado.json` | Sinal de vida, TVs conectadas e o que está tocando em cada uma. Gravado quando algo muda e a cada 15 s |
| `historico.jsonl` | Cada vídeo tocado, com canal, selo e decisão |

## `filtro.json`

- `ativo`: `false` desliga o filtro. Ele vale para a TV toda, não só para um perfil.
- `modo`: `pular` ou `observar` (só registra).
- `pontos_para_pular`: soma de indícios para pular vídeo sem selo; `0` desativa.
- `pesos`: pontos de cada indício. `poucos_inscritos` (menos que o valor de `poucos_inscritos`),
  `canal_novo` (criado há menos de `canal_novo_dias`), `titulo_tipico`, `titulos_recentes` (vários
  títulos típicos), `roteiro_copiado` (título quase igual ao de outro canal), `um_selo` e
  `varios_selos` (selo nos 4 vídeos mais recentes). `0` ignora o indício.
- `aislist_horas`: de quantas em quantas horas conferir a AiSList (padrão 6; ela é publicada a cada 8).
  Só baixa de novo se mudou. A situação fica em `aislist.json`.
- `canal_grande`: a partir desse número de inscritos, o canal nunca pontua.
- `selos_para_bloquear_canal`: vídeos com selo até o canal inteiro ser pulado; `0` desativa.
- `max_pulos_seguidos`: pulos em 2 minutos antes de só encerrar o vídeo, sem tocar outro.
- `versao_cliente_youtube`: atualize se todos os vídeos aparecerem como "sem dados".

O selo é lido por um endpoint não oficial do YouTube, que pode mudar sem aviso. Se a
consulta falhar, o vídeo é liberado.

Testes: `.venv/bin/python -m unittest discover tests`
