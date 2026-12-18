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
| `ip_teste` | não | host do Netwatch, **um diferente por link**. Vazio = um root server automático; `"nenhum"` = sem Netwatch |
| `velocidade` | sim | Mbps (aceita decimais) |
| `ativo` | não | `true`/`"yes"` (padrão) |
| `dist_link`, `dist_main` | não | distâncias na tabela do link e na main |
| `tipo` | não | `estatico`, `pppoe` ou `dhcp` (detecta `pppoe` pelo nome da interface) |
| `ip_wan` | não | IP fixo da WAN: gera `src-nat` fixo no lugar do masquerade |
| `vrf` | não | `vrf-interface` da rota na main |

Gerais: `lan_list` (interface-list da LAN, padrão `LAN`), `lista_wan`
(padrão `WAN`, criada se não existir), `redes_locais` (redes que não entram no
PCC), `nat`, `snat_automatico`, `failover`, `firewall`, `max_buckets`,
`tolerancia`, `classificador`.

## NAT

`nat` escolhe o modo (ou `--nat` na linha de comando):

- `lista` (padrão): um masquerade só, `out-interface-list=WAN`.
- `interface`: um masquerade por WAN.
- `nenhum`: não gera NAT.

Com `snat_automatico: true` (padrão), links PPPoE e DHCP ganham uma regra
`src-nat` (`PCC SNAT <link>`) que é atualizada sozinha com o IP recebido, sem
o custo do masquerade:

- **PPPoE**: cria o perfil `PCC-<link>` com `on-up`/`on-down` e aplica no
  `pppoe-client`. O `on-up` (escrito com chaves, sem escapes) espera 2 s, lê o IP
  da própria interface em `/ip address`, grava na regra, ativa e registra no log.
- **DHCP**: o `script` do `dhcp-client` (com `add-default-route=no`) atualiza,
  ao pegar o lease, o gateway de todas as rotas do link com
  `$"gateway-address"` e a regra de src-nat com `$"lease-address"`. Ao perder o
  lease, desativa as rotas e a regra. Se o gateway não for informado, as rotas
  nascem desativadas e só sobem com o primeiro lease.

O masquerade continua como rede de segurança abaixo das regras de src-nat:
se o src-nat estiver desativado, o pacote ainda sai com o IP público em vez
do IP privado da LAN. Todas as regras de srcnat levam `ipsec-policy=out,none`,
para não NATear o tráfego que segue por um túnel IPsec.

**Não precisa de scheduler.** Os dois são ganchos por evento do RouterOS e
ficam gravados na própria configuração: o `on-up`/`on-down` dentro do perfil
PPP (`/ppp profile`) e o script dentro do `/ip dhcp-client`. O `on-up` roda a
cada conexão PPPoE (inclusive após reboot, queda ou troca de IP, que no PPPoE
sempre vem com uma nova sessão). O script do DHCP roda quando o lease é obtido,
renovado com mudança ou perdido. Ao pegar o lease de novo, ele reativa as
rotas do link.

## Firewall padrão (opcional)

Ative com `"firewall": {...}` no JSON ou `--firewall`. Política: libera o
necessário e bloqueia o resto.

- **RAW**: descarta da WAN a address-list `lista_bloqueio` (padrão `Scanner`,
  a mesma que o Suricata/FastNetMon alimenta), bogons e porta 0.
  `bloquear_privados_wan: true` também descarta RFC1918/CGNAT vindos da WAN;
  deixe `false` se alguma WAN usa IP privado (ONU em modo roteador, CGNAT).
- **ICMP em chains próprias** (`icmp: true`): só passa o necessário, echo
  reply, unreachable (net/host/port, frag-needed para PMTUD, admin prohibited),
  TTL exceeded (traceroute) e parameter problem. Redirect, timestamp, router
  advertisement, address mask etc. são descartados.
  - `icmp-raw` (RAW, só da WAN): descarta os tipos inúteis antes do conntrack
    e limita echo-request a `icmp_limite_raw` (padrão `50,100:packet`).
  - `icmp-in` (input): ping da LAN livre; da WAN limitado a `icmp_limite_wan`
    (padrão `5,10:packet`).
  - `icmp-fwd` (forward): ping só sai da LAN; da WAN para dentro só respostas
    e erros.
- **INPUT**: estabelecidas, ICMP pela chain `icmp-in`, tudo da LAN e da WAN só as portas
  de `portas_router` (com `origem` opcional = address-list). Resto: drop.
- **FORWARD**: estabelecidas, LAN → WAN, entre redes da LAN (`lan_para_lan`),
  portas encaminhadas e o resto em drop.
- **DST-NAT** (desligado por padrão): com `"dstnat_ativo": true`, cada item de
  `encaminhamentos` (`proto`, `porta`, `para`, `para_porta`, `link` opcional)
  gera o dst-nat e a regra de forward que o libera. Sem isso, nada de dst-nat
  é gerado.
- **Blackholes** (`blackholes: true`, padrão): rotas `blackhole distance=254`
  na main para as redes não roteáveis (RFC 1918, 100.64.0.0/10, 0.0.0.0/8,
  127.0.0.0/8, 169.254.0.0/16, 192.0.0.0/24, 192.0.2.0/24, 192.88.99.0/24,
  198.18.0.0/15, 198.51.100.0/24, 203.0.113.0/24, 240.0.0.0/4). Qualquer rota
  real (conectada, estática, VPN, OSPF, BGP) tem distância menor e vence; o
  que ficar sem rota por erro de config é descartado em vez de vazar pela
  default. Essas redes também entram na `PCC-LOCAL`, então não são marcadas
  pelo PCC. Multicast (224.0.0.0/4) fica de fora para não afetar IGMP/PIM.
- **Destinos fixos** (`destinos_fixos`): bancos e sites do governo que validam
  o IP de origem saem sempre pelo mesmo `link` (vazio = primeiro link ativo),
  com o failover da tabela como reserva. A address-list `PCC-FIXO` vem
  pré-preenchida com os principais bancos do Brasil (`"lista": null` usa essa
  lista; passe uma lista própria para trocar). **Revise e complete a lista**:
  bancos usam CDN e muitos subdomínios, e o FQDN não pega tudo; inclua blocos
  de IP quando precisar. A regra de mangle `PCC destinos fixos via <link>` pode
  ser ligada/desligada no roteador (`"ativo": false` gera desligada).
- **Anti-vazamento** (`anti_vazamento: true`, padrão): descarta pacotes com
  origem privada/CGNAT saindo pela WAN em conexões que não passaram por
  srcnat. **Por que existe:** se o src-nat estiver desativado ou o masquerade
  tiver sido removido ou ficado fora de ordem, o tráfego sairia com o IP
  privado da LAN e exporia o endereçamento interno. Os blackholes não cobrem
  isso, porque agem pelo destino (que é público). Como o srcnat só é decidido
  no postrouting, depois do forward, a regra olha conexões já estabelecidas e
  fica antes do accept de estabelecidas; no pior caso só o primeiro pacote
  escapa. Respostas de portas encaminhadas (dstnat) e tráfego para túnel IPsec
  ficam de fora. O masquerade de reserva continua: um evita o vazamento, o
  outro descarta se mesmo assim acontecer.
- Sem FastTrack, porque ele pula o mangle e quebra o PCC.

## Perfil leve e uso de CPU

O que pesa na CPU não é o tamanho do script, e sim quantas regras cada pacote
atravessa. Por isso o mangle sempre usa chains de jump: só conexões **novas** e
sem marca entram em `pcc-wan`/`pcc-lan`, onde ficam a simetria, os destinos
fixos e os buckets. Um pacote de conexão já estabelecida passa só pelos 2 jumps
e pelas regras de `mark-routing` (uma por link), não importa quantos buckets
existam. No filter, `established,related` é sempre a primeira regra. O script
também sai agrupado por menu (`/ip firewall mangle` + `add ...`), mais curto de
ler.

`--perfil leve` (ou `"perfil": "leve"`), para hEX/hAP:

- até 16 buckets com tolerância de 2 p.p. (o completo usa 32 e 1 p.p.);
- Netwatch a cada 30 s em vez de 10 s;
- RAW sem as regras de porta 0.

`max_buckets` e `tolerancia` informados no JSON ou na linha de comando têm
prioridade sobre o perfil. O maior custo que sobra num hEX é rodar sem
FastTrack, que o PCC exige; para medir, use `/tool profile` durante um teste de
velocidade.

Importe pela LAN e revise a ordem se o roteador já tiver regras (ex.: defconf):
os comandos `add` entram no fim de cada chain.

## O que o script gera

- `/routing table` por link (`to_<link>`, que também é o routing-mark; a marca de conexão é `<link>_conn`).
- Mangle: conexões que **entram** por uma WAN voltam por ela; PCC da LAN só
  para conexões sem marca; `mark-routing` para LAN e para o próprio roteador,
  para **todos** os links (antes havia regras fixas só para LINK1/LINK2).
- NAT masquerade por WAN.
- Rota default em cada tabela e na main, e **failover**: cada tabela tem os
  outros links com distância maior, para o tráfego de um link caído não ser
  descartado.
- Netwatch testando, por padrão, os **root servers** (a.root-servers.net
  198.41.0.4, b 170.247.170.2, c 192.33.4.12 …), um diferente por link, em vez
  de resolvedores públicos como 8.8.8.8 ou 1.1.1.1. São anycast, operados por
  12 organizações diferentes e não dependem de um único provedor.
  `"netwatch_root": false` desliga a atribuição automática.
- Rota /32 do IP de teste na **main** (que é a tabela usada pelo
  Netwatch) e um blackhole de reserva, para o teste não sair por outro link.
  Ao cair, o Netwatch desativa todas as rotas com `comment=<nome do link>`.

O script foi pensado para ser importado uma vez: importar de novo duplica regras.
Revise o script antes de importar (`/import generated_script.rsc`),
principalmente se o roteador já tiver regras de mangle ou NAT.
