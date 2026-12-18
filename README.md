# Gerador de Load Balance PCC + Failover para MikroTik (RouterOS v7)

Gera um script `.rsc` com tabelas de roteamento, mangle PCC, NAT, rotas com
failover e Netwatch para **qualquer quantidade de links**, com a divisão do
tráfego proporcional à velocidade de cada um.

## Como o cálculo dos buckets funciona

O PCC divide as conexões novas em `N` buckets iguais (`classificador:N/0` … `N/N-1`).
Cada link recebe uma quantidade de buckets proporcional à sua velocidade:

1. Se a proporção exata cabe no limite (`max_buckets`, padrão 32), ela é usada.
   Ex.: 1000/500/500 → 2/1/1; 700/600 com `--tolerancia 0` → 7/6.
2. Senão, o programa testa cada total de buckets e reparte pelo **método do
   maior resto**, escolhendo o **menor** total em que nenhum link fica mais de
   `tolerancia` pontos percentuais (padrão 1,0) fora da sua fatia ideal.
3. Todo link ativo recebe pelo menos 1 bucket. Links inativos ficam fora do PCC.

```
$ python3 mikrotik_pcc.py --calc 700 600
Link                Mbps    Ideal  Buckets   Obtido    Erro
LINK1                700    53.8%        6    54.5%   +0.7
LINK2                600    46.2%        5    45.5%   -0.7
Total de buckets: 11
```

> A versão anterior usava `ceil(velocidade / menor)`, que para 700/600 dava
> 2/1 (66%/33%) em vez de ~54%/46%.

## Uso

```bash
python3 mikrotik_pcc.py                              # interativo
python3 mikrotik_pcc.py --config exemplo.json        # gera generated_script.rsc
python3 mikrotik_pcc.py --config exemplo.json -o -   # mostra na tela
python3 mikrotik_pcc.py --config exemplo.json --preview
python3 mikrotik_pcc.py --calc 1000 500 300 100      # só o cálculo
```

Opções: `--max-buckets`, `--tolerancia`, `--classificador`
(padrão `both-addresses`, que mantém o mesmo cliente/destino no mesmo link e
evita quebrar sessões HTTPS e bancos; `src-address-and-port` distribui mais
mas pode causar esse problema).

`Load Balance Mikrotik.py` continua funcionando e chama o novo programa.

## Arquivo JSON

Veja [`exemplo.json`](exemplo.json). Campos por link:

| Campo | Obrigatório | Descrição |
|---|---|---|
| `nome` | sim | nome da tabela/marca, sem espaços |
| `iface` | sim | interface WAN (ex.: `ether2`, `pppoe-out1`) |
| `gateway` | não | IP do gateway; vazio usa a própria interface (PPPoE/LTE) |
| `ip_teste` | não | host do Netwatch, **um diferente por link** |
| `velocidade` | sim | Mbps (aceita decimais) |
| `ativo` | não | `true`/`"yes"` (padrão) |
| `dist_link`, `dist_main` | não | distâncias na tabela do link e na main |
| `vrf` | não | `vrf-interface` da rota na main |

Gerais: `lan_list` (interface-list da LAN, padrão `LAN`), `redes_locais`
(redes que não entram no PCC), `nat`, `failover`, `max_buckets`, `tolerancia`,
`classificador`.

## O que o script gera

- `/routing table` por link.
- Mangle: conexões que **entram** por uma WAN voltam por ela; PCC da LAN só
  para conexões sem marca; `mark-routing` para LAN e para o próprio roteador,
  para **todos** os links (antes havia regras fixas só para LINK1/LINK2).
- NAT masquerade por WAN.
- Rota default em cada tabela e na main, e **failover**: cada tabela tem os
  outros links com distância maior, para o tráfego de um link caído não ser
  descartado.
- Netwatch com rota /32 do IP de teste na **main** (que é a tabela usada pelo
  Netwatch) e um blackhole de reserva, para o teste não sair por outro link.
  Ao cair, o Netwatch desativa todas as rotas com `comment=<nome do link>`.

## Testes

```bash
python3 -m unittest discover -s tests -v
```

Revise o script antes de importar (`/import generated_script.rsc`),
principalmente se o roteador já tiver regras de mangle ou NAT.
