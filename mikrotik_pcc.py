#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Gerador de script MikroTik RouterOS v7 para Load Balance com PCC e failover.

Funciona com qualquer quantidade de links. O número de buckets do PCC é
calculado de forma proporcional à velocidade de cada link (método do maior
resto), escolhendo o menor total de buckets que mantém o erro de cada link
dentro da tolerância.

Uso:
  python3 mikrotik_pcc.py                       # modo interativo
  python3 mikrotik_pcc.py --config links.json   # lê os links de um JSON
  python3 mikrotik_pcc.py --config links.json --preview   # só mostra o cálculo
  python3 mikrotik_pcc.py --calc 700 600 300    # só calcula os buckets
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import math
import re
import sys
from dataclasses import dataclass, field
from fractions import Fraction
from functools import reduce
from typing import Iterable

PCC_CLASSIFIERS = (
    "src-address",
    "dst-address",
    "both-addresses",
    "src-port",
    "dst-port",
    "both-ports",
    "src-address-and-port",
    "dst-address-and-port",
    "both-addresses-and-ports",
)

NAME_RE = re.compile(r"^[A-Za-z0-9_.\-]+$")


# --------------------------------------------------------------------------
# Cálculo dos buckets
# --------------------------------------------------------------------------

def _largest_remainder(weights: list[Fraction], total: int) -> list[int]:
    """Distribui `total` buckets proporcionalmente a `weights`, mínimo 1 cada."""
    n = len(weights)
    if total < n:
        raise ValueError("total de buckets menor que o número de links")
    soma = sum(weights)
    # Reserva 1 bucket por link e reparte o restante proporcionalmente,
    # sem deixar nenhum link acima da sua cota ideal quando possível.
    ideal = [w / soma * total for w in weights]
    alloc = [max(1, math.floor(q)) for q in ideal]
    # Se o mínimo de 1 estourou o total, tira dos que mais excederam a cota.
    while sum(alloc) > total:
        i = max(
            (k for k in range(n) if alloc[k] > 1),
            key=lambda k: alloc[k] - ideal[k],
        )
        alloc[i] -= 1
    # Entrega o que sobrou aos maiores restos.
    while sum(alloc) < total:
        i = max(range(n), key=lambda k: (ideal[k] - alloc[k], weights[k]))
        alloc[i] += 1
    return alloc


def _max_error(weights: list[Fraction], alloc: list[int]) -> float:
    """Maior diferença, em pontos percentuais, entre a fatia ideal e a obtida."""
    soma_w = sum(weights)
    soma_a = sum(alloc)
    return max(
        abs(float(w / soma_w) - a / soma_a) * 100 for w, a in zip(weights, alloc)
    )


def calcular_buckets(
    velocidades: Iterable[float],
    max_buckets: int = 32,
    tolerancia: float = 1.0,
) -> list[int]:
    """
    Retorna quantos buckets cada link recebe.

    - Proporção exata quando ela cabe em `max_buckets` (ex.: 700/600 -> 7/6).
    - Caso contrário, o menor total cujo erro por link seja <= `tolerancia`
      pontos percentuais; se nenhum atingir, o total com menor erro.
    """
    weights = [Fraction(str(v)) for v in velocidades]
    if not weights:
        return []
    if any(w <= 0 for w in weights):
        raise ValueError("todas as velocidades precisam ser maiores que zero")
    n = len(weights)
    if n == 1:
        return [1]
    if max_buckets < n:
        raise ValueError(f"max_buckets ({max_buckets}) menor que o número de links ({n})")

    # Proporção exata reduzida pelo MDC (funciona com casas decimais).
    den = reduce(lambda a, b: a * b // math.gcd(a, b), (w.denominator for w in weights))
    inteiros = [int(w * den) for w in weights]
    g = reduce(math.gcd, inteiros)
    exata = [x // g for x in inteiros]

    melhor, melhor_erro = None, float("inf")
    for total in range(n, max_buckets + 1):
        if total == sum(exata):
            return exata
        alloc = _largest_remainder(weights, total)
        erro = _max_error(weights, alloc)
        if erro <= tolerancia:
            return alloc
        if erro < melhor_erro - 1e-9:
            melhor, melhor_erro = alloc, erro
    return melhor


# --------------------------------------------------------------------------
# Modelo dos links
# --------------------------------------------------------------------------

@dataclass
class Link:
    nome: str
    iface: str
    gateway: str = ""          # vazio = usa a própria interface (PPPoE/LTE)
    ip_teste: str = ""
    ativo: bool = True
    dist_link: int = 1
    dist_main: int = 1
    velocidade: float = 100.0
    vrf: str = ""
    tipo: str = ""             # estatico | pppoe | dhcp (vazio = detecta)
    ip_wan: str = ""           # IP fixo da WAN, para src-nat em link estático
    buckets: int = field(default=0, compare=False)

    def __post_init__(self):
        if not self.tipo:
            self.tipo = "pppoe" if "pppoe" in self.iface.lower() else "estatico"
        self.tipo = self.tipo.lower()

    @property
    def gw(self) -> str:
        # DHCP sem gateway conhecido: a rota nasce desativada e o script do
        # dhcp-client coloca o gateway certo quando pegar o lease.
        return self.gateway or self.iface

    @property
    def conn(self) -> str:
        """Marca de conexão do link."""
        return f"{self.nome}_conn"

    @property
    def tabela(self) -> str:
        """Tabela de roteamento = routing-mark do link (no v7 precisam ser iguais)."""
        return f"to_{self.nome}"

    @property
    def rota_pendente(self) -> bool:
        return self.tipo == "dhcp" and not self.gateway

    @property
    def check(self) -> str:
        # check-gateway=ping só faz sentido com gateway IP; em PPPoE a rota
        # já cai sozinha quando a interface cai.
        return " check-gateway=ping" if self.tipo != "pppoe" else ""

    @classmethod
    def from_dict(cls, d: dict) -> "Link":
        ativo = d.get("ativo", True)
        if isinstance(ativo, str):
            ativo = ativo.strip().lower() in ("yes", "y", "sim", "s", "true", "1")
        return cls(
            nome=str(d["nome"]).strip(),
            iface=str(d["iface"]).strip(),
            gateway=str(d.get("gateway", "") or "").strip(),
            ip_teste=str(d.get("ip_teste", "") or "").strip(),
            ativo=bool(ativo),
            dist_link=int(d.get("dist_link", 1)),
            dist_main=int(d.get("dist_main", 1)),
            velocidade=float(d.get("velocidade", 100)),
            vrf=str(d.get("vrf", "") or "").strip(),
            tipo=str(d.get("tipo", "") or "").strip(),
            ip_wan=str(d.get("ip_wan", "") or "").strip(),
        )


# Perfil leve: menos buckets (só pesam em conexão nova), Netwatch a cada 30s
# e RAW sem as regras de porta 0.
PERFIS = {
    "completo": {"max_buckets": 32, "tolerancia": 1.0},
    "leve": {"max_buckets": 16, "tolerancia": 2.0},
}


@dataclass
class Config:
    links: list[Link]
    lan_list: str = "LAN"
    redes_locais: list[str] = field(default_factory=list)
    classificador: str = "both-addresses"
    max_buckets: int = 32
    tolerancia: float = 1.0
    nat: str = "lista"           # lista | interface | nenhum
    lista_wan: str = "WAN"
    snat_automatico: bool = True # src-nat atualizado por script em PPPoE/DHCP
    failover: bool = True
    firewall: dict | None = None # None = não gera firewall
    perfil: str = "completo"     # completo | leve (caixas pequenas: hEX, hAP)
    netwatch_root: bool = True   # ip_teste vazio = um root server por link

    @classmethod
    def from_dict(cls, d: dict) -> "Config":
        perfil = str(d.get("perfil", "completo")).lower()
        padrao = PERFIS.get(perfil, PERFIS["completo"])
        return cls(
            links=[Link.from_dict(x) for x in d["links"]],
            lan_list=d.get("lan_list", "LAN"),
            redes_locais=list(d.get("redes_locais", [])),
            classificador=d.get("classificador", "both-addresses"),
            max_buckets=int(d.get("max_buckets", padrao["max_buckets"])),
            tolerancia=float(d.get("tolerancia", padrao["tolerancia"])),
            nat=_modo_nat(d.get("nat", "lista")),
            lista_wan=d.get("lista_wan", "WAN"),
            snat_automatico=bool(d.get("snat_automatico", True)),
            failover=bool(d.get("failover", True)),
            firewall=_firewall_cfg(d.get("firewall")),
            perfil=perfil,
            netwatch_root=bool(d.get("netwatch_root", True)),
        )


def _modo_nat(v) -> str:
    if v is True:
        return "lista"
    if v is False or v is None:
        return "nenhum"
    return str(v).strip().lower()


FIREWALL_PADRAO = {
    "lista_bloqueio": "Scanner",     # address-list descartada já no RAW
    "bloquear_privados_wan": False,  # True só se nenhuma WAN usa IP privado/CGNAT
    "icmp": True,                    # chains icmp-raw/icmp-in/icmp-fwd
    "icmp_limite_wan": "5,10:packet",    # echo-request da WAN para o roteador
    "icmp_limite_raw": "50,100:packet",  # teto de ICMP da WAN antes do conntrack
    "lan_para_lan": True,            # libera tráfego entre VLANs/redes da LAN
    "blackholes": True,              # blackhole distance=254 para redes não roteáveis
    "anti_vazamento": True,          # descarta IP privado saindo pela WAN sem NAT
    "portas_router": [],             # [{"proto": "udp", "porta": "51820", "comentario": "WireGuard", "origem": "lista"}]
    "dstnat_ativo": False,           # True para gerar os encaminhamentos abaixo
    "encaminhamentos": [],
    # Sites que validam o IP de origem (bancos, gov): saem sempre por um link.
    # A lista é um ponto de partida: revise e complete com os seus.
    "destinos_fixos": {
        "ativo": True,
        "link": "",                  # vazio = primeiro link ativo
        "lista": None,               # None = lista padrão de bancos abaixo
    },           # [{"proto": "tcp", "porta": "8080", "para": "192.168.10.5", "para_porta": "80", "link": "LINK1"}]
}


def _firewall_cfg(v):
    if not v:
        return None
    cfg = dict(FIREWALL_PADRAO)
    cfg["destinos_fixos"] = dict(FIREWALL_PADRAO["destinos_fixos"])
    if isinstance(v, dict):
        for k, val in v.items():
            if k == "destinos_fixos" and isinstance(val, dict):
                cfg[k].update(val)
            else:
                cfg[k] = val
    return cfg


# Root servers (IPv4, IANA). Anycast, operados por 12 organizações e sem
# dependência de um provedor de DNS público: bons alvos para o Netwatch.
ROOT_SERVERS = [
    ("198.41.0.4", "a.root-servers.net"),
    ("170.247.170.2", "b.root-servers.net"),
    ("192.33.4.12", "c.root-servers.net"),
    ("199.7.91.13", "d.root-servers.net"),
    ("192.203.230.10", "e.root-servers.net"),
    ("192.5.5.241", "f.root-servers.net"),
    ("192.112.36.4", "g.root-servers.net"),
    ("198.97.190.53", "h.root-servers.net"),
    ("192.36.148.17", "i.root-servers.net"),
    ("192.58.128.30", "j.root-servers.net"),
    ("193.0.14.129", "k.root-servers.net"),
    ("199.7.83.42", "l.root-servers.net"),
    ("202.12.27.33", "m.root-servers.net"),
]
SEM_TESTE = ("nenhum", "none", "no", "-")


def atribuir_testes(cfg: "Config") -> None:
    """Link sem ip_teste recebe um root server diferente dos já usados.
    ip_teste = "nenhum" desliga o Netwatch daquele link."""
    usados = {l.ip_teste for l in cfg.links}
    livres = [ip for ip, _ in ROOT_SERVERS if ip not in usados]
    for l in cfg.links:
        if l.ip_teste.lower() in SEM_TESTE:
            l.ip_teste = ""
            l.sem_teste = True
        elif not l.ip_teste and not getattr(l, "sem_teste", False) and cfg.netwatch_root and livres:
            l.ip_teste = livres.pop(0)


def validar(cfg: Config) -> list[str]:
    atribuir_testes(cfg)
    erros = []
    if cfg.netwatch_root:
        for l in cfg.links:
            if not l.ip_teste and not getattr(l, "sem_teste", False):
                erros.append(
                    f"{l.nome}: acabaram os {len(ROOT_SERVERS)} root servers para o Netwatch; "
                    "informe ip_teste ou use \"nenhum\""
                )
    if not cfg.links:
        erros.append("nenhum link informado")
    nomes = [l.nome for l in cfg.links]
    for nome in set(n for n in nomes if nomes.count(n) > 1):
        erros.append(f"nome de link repetido: {nome}")
    testes = [l.ip_teste for l in cfg.links if l.ip_teste]
    for ip in set(t for t in testes if testes.count(t) > 1):
        erros.append(
            f"IP de teste {ip} usado em mais de um link: cada link precisa do seu, "
            "pois a rota /32 do teste força a saída por aquele link"
        )
    for l in cfg.links:
        if not NAME_RE.match(l.nome):
            erros.append(f"nome inválido '{l.nome}': use letras, números, '-', '_' ou '.'")
        if not l.iface:
            erros.append(f"{l.nome}: interface não informada")
        if l.velocidade <= 0:
            erros.append(f"{l.nome}: velocidade precisa ser maior que zero")
        for campo in ("gateway", "ip_teste"):
            valor = getattr(l, campo)
            if valor:
                try:
                    ipaddress.ip_address(valor)
                except ValueError:
                    erros.append(f"{l.nome}: {campo} '{valor}' não é um IP válido")
    for rede in cfg.redes_locais:
        try:
            ipaddress.ip_network(rede, strict=False)
        except ValueError:
            erros.append(f"rede local inválida: {rede}")
    for l in cfg.links:
        if l.tipo not in ("estatico", "pppoe", "dhcp"):
            erros.append(f"{l.nome}: tipo '{l.tipo}' inválido (estatico, pppoe ou dhcp)")
        if l.tipo == "estatico" and not l.gateway:
            erros.append(f"{l.nome}: link estático precisa de gateway")
        if l.ip_wan:
            try:
                ipaddress.ip_address(l.ip_wan)
            except ValueError:
                erros.append(f"{l.nome}: ip_wan '{l.ip_wan}' não é um IP válido")
    if cfg.nat not in ("lista", "interface", "nenhum"):
        erros.append(f"nat '{cfg.nat}' inválido (lista, interface ou nenhum)")
    if cfg.firewall:
        nomes_links = {l.nome for l in cfg.links}
        for r in cfg.firewall.get("portas_router", []) + cfg.firewall.get("encaminhamentos", []):
            if str(r.get("proto", "tcp")).lower() not in ("tcp", "udp"):
                erros.append(f"firewall: proto inválido em {r}")
            if not re.match(r"^[0-9,\-]+$", str(r.get("porta", ""))):
                erros.append(f"firewall: porta inválida em {r}")
        for r in cfg.firewall.get("encaminhamentos", []):
            try:
                ipaddress.ip_address(str(r.get("para", "")))
            except ValueError:
                erros.append(f"firewall: encaminhamento sem IP de destino válido: {r}")
            if r.get("link") and r["link"] not in nomes_links:
                erros.append(f"firewall: encaminhamento para link inexistente: {r['link']}")
    fixo = _destinos_fixos(cfg) if cfg.firewall and any(l.ativo for l in cfg.links) else None
    if fixo and fixo["link"] not in {l.nome for l in cfg.links}:
        erros.append(f"destinos_fixos: link inexistente: {fixo['link']}")
    if cfg.perfil not in ("completo", "leve"):
        erros.append(f"perfil '{cfg.perfil}' inválido (completo ou leve)")
    if cfg.classificador not in PCC_CLASSIFIERS:
        erros.append(f"classificador inválido: {cfg.classificador}")
    if not any(l.ativo for l in cfg.links):
        erros.append("nenhum link ativo para balancear")
    return erros


def distribuir(cfg: Config) -> int:
    """Preenche `buckets` de cada link ativo e devolve o total."""
    ativos = [l for l in cfg.links if l.ativo]
    for l in cfg.links:
        l.buckets = 0
    for l, b in zip(ativos, calcular_buckets(
        [l.velocidade for l in ativos], cfg.max_buckets, cfg.tolerancia
    )):
        l.buckets = b
    return sum(l.buckets for l in cfg.links)


def resumo(cfg: Config) -> str:
    total = distribuir(cfg)
    soma_vel = sum(l.velocidade for l in cfg.links if l.ativo)
    linhas = [f"{'Link':<16}{'Mbps':>8}{'Ideal':>9}{'Buckets':>9}{'Obtido':>9}{'Erro':>8}"]
    for l in cfg.links:
        if not l.ativo:
            linhas.append(f"{l.nome:<16}{l.velocidade:>8g}{'inativo, fora do PCC':>43}")
            continue
        ideal = l.velocidade / soma_vel * 100
        obtido = l.buckets / total * 100
        linhas.append(
            f"{l.nome:<16}{l.velocidade:>8g}{ideal:>8.1f}%{l.buckets:>9}"
            f"{obtido:>8.1f}%{obtido - ideal:>+7.1f}"
        )
    linhas.append(f"Total de buckets: {total}")
    return "\n".join(linhas)


# --------------------------------------------------------------------------
# Geração do script .rsc
# --------------------------------------------------------------------------

def _q(texto: str) -> str:
    """Aspas para strings RouterOS."""
    return '"' + texto.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _qs(script: str) -> str:
    """Aspas para o corpo de um script: escapa também o $ para ele não ser
    expandido na hora do /import, só quando o script rodar."""
    return '"' + script.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$") + '"'


def _se_nao_existe(find: str, add: str) -> str:
    return f":if ([:len [{find}]] = 0) do={{{add}}}"


def gerar_script(cfg: Config) -> str:
    erros = validar(cfg)
    if erros:
        raise ValueError("\n".join(erros))
    total = distribuir(cfg)
    ativos = [l for l in cfg.links if l.ativo]
    out: list[str] = []
    add = out.append

    add("# Script gerado por mikrotik_pcc.py - RouterOS v7")
    add("# Load Balance PCC + failover para %d link(s)" % len(cfg.links))
    for linha in resumo(cfg).splitlines():
        add("#   " + linha)
    add("")

    add("# --- Tabelas de roteamento ---")
    for l in cfg.links:
        add(f"/routing table add disabled=no fib name={l.tabela}")
    add("")

    if True:  # usada no mangle, NAT e firewall
        add(f"# --- Interface list {cfg.lista_wan} ---")
        add(_se_nao_existe(f"/interface list find name={cfg.lista_wan}",
                           f"/interface list add name={cfg.lista_wan}"))
        for l in cfg.links:
            add(_se_nao_existe(
                f"/interface list member find list={cfg.lista_wan} interface={l.iface}",
                f"/interface list member add list={cfg.lista_wan} interface={l.iface}"))
        add("")

    excluir = _redes_fora_do_pcc(cfg)
    if excluir:
        add("# --- Redes locais/não roteáveis (não entram no balanceamento) ---")
        for rede, coment in excluir:
            add(f"/ip firewall address-list add list=PCC-LOCAL address={rede} comment={_q(coment)}")
        add("")

    wan, lan = cfg.lista_wan, cfg.lan_list
    local = " dst-address-list=!PCC-LOCAL" if excluir else ""
    add("# --- Mangle ---")
    add("# Só conexões NOVAS e sem marca entram nas chains pcc-wan/pcc-lan. Um pacote")
    add("# de conexão já estabelecida passa só pelos 2 jumps e pelas regras de rota,")
    add("# não pelos buckets: é isso que mantém a CPU baixa.")
    add(
        f"/ip firewall mangle add chain=prerouting action=jump jump-target=pcc-wan "
        f"in-interface-list={wan} connection-state=new connection-mark=no-mark "
        f"comment={_q('PCC novas da WAN')}"
    )
    add(
        f"/ip firewall mangle add chain=prerouting action=jump jump-target=pcc-lan "
        f"in-interface-list={lan} connection-state=new connection-mark=no-mark "
        f"dst-address-type=!local{local} comment={_q('PCC novas da LAN')}"
    )
    add("# Simetria: conexão que entra por uma WAN sai pela mesma WAN.")
    for l in cfg.links:
        dis = "no" if l.ativo else "yes"
        add(
            f"/ip firewall mangle add chain=pcc-wan action=mark-connection "
            f"in-interface={l.iface} new-connection-mark={l.conn} passthrough=yes "
            f"disabled={dis} comment={_q('PCC entrada ' + l.nome)}"
        )
    fixo = _destinos_fixos(cfg)
    if fixo:
        alvo = next(l for l in cfg.links if l.nome == fixo["link"])
        add("# Destinos fixos (bancos etc.): sempre pelo mesmo link, fora do PCC.")
        add("# Ligue/desligue esta regra; revise e complete a address-list PCC-FIXO.")
        add(
            f"/ip firewall mangle add chain=pcc-lan action=mark-connection "
            f"dst-address-list=PCC-FIXO new-connection-mark={alvo.conn} passthrough=yes "
            f"disabled={'no' if fixo.get('ativo', True) else 'yes'} "
            f"comment={_q('PCC destinos fixos via ' + alvo.nome)}"
        )
    add(f"# PCC: {total} buckets, classificador {cfg.classificador}.")
    offset = 0
    for l in ativos:
        for b in range(l.buckets):
            add(
                f"/ip firewall mangle add chain=pcc-lan action=mark-connection "
                f"connection-mark=no-mark "
                f"per-connection-classifier={cfg.classificador}:{total}/{offset} "
                f"new-connection-mark={l.conn} passthrough=yes "
                f"comment={_q(f'PCC {l.nome} bucket {b + 1}/{l.buckets}')}"
            )
            offset += 1
    add("")

    add("# --- Mangle: marcação de rota (LAN e o próprio roteador) ---")
    add("# Fica depois do PCC para o 1º pacote de uma conexão nova da LAN já sair")
    add("# pela tabela do link; vale também para as conexões marcadas na entrada.")
    for l in cfg.links:
        dis = "no" if l.ativo else "yes"
        add(
            f"/ip firewall mangle add chain=prerouting action=mark-routing "
            f"in-interface-list={cfg.lan_list} connection-mark={l.conn} "
            f"new-routing-mark={l.tabela} passthrough=no disabled={dis} "
            f"comment={_q('PCC rota LAN ' + l.nome)}"
        )
        add(
            f"/ip firewall mangle add chain=output action=mark-routing "
            f"connection-mark={l.conn} new-routing-mark={l.tabela} passthrough=no "
            f"disabled={dis} comment={_q('PCC rota router ' + l.nome)}"
        )
    add("")

    if cfg.nat != "nenhum":
        add("# --- NAT ---")
        add("# As regras de src-nat precisam ficar ACIMA de qualquer masquerade que já")
        add("# exista no roteador (ex.: a da defconf), senão nunca são usadas.")
        add("# ipsec-policy=out,none: tráfego que vai para um túnel IPsec não é NATeado.")
        add("# O masquerade fica como reserva caso o src-nat esteja desativado.")
        for l in cfg.links:
            dis = "no" if l.ativo else "yes"
            if l.ip_wan:
                add(
                    f"/ip firewall nat add chain=srcnat action=src-nat ipsec-policy=out,none out-interface={l.iface} "
                    f"to-addresses={l.ip_wan} disabled={dis} comment={_q('PCC SNAT ' + l.nome)}"
                )
            elif cfg.snat_automatico and l.tipo in ("pppoe", "dhcp"):
                # Nasce desativada; o script do PPP/DHCP preenche o IP e ativa.
                add(
                    f"/ip firewall nat add chain=srcnat action=src-nat ipsec-policy=out,none out-interface={l.iface} "
                    f"to-addresses=0.0.0.0 disabled=yes comment={_q('PCC SNAT ' + l.nome)}"
                )
        if cfg.nat == "lista":
            add(
                f"/ip firewall nat add chain=srcnat action=masquerade ipsec-policy=out,none "
                f"out-interface-list={cfg.lista_wan} comment={_q('PCC NAT ' + cfg.lista_wan)}"
            )
        else:
            for l in cfg.links:
                add(
                    f"/ip firewall nat add chain=srcnat action=masquerade ipsec-policy=out,none "
                    f"out-interface={l.iface} comment={_q('PCC NAT ' + l.nome)}"
                )
        add("")

    add("# --- Rotas ---")
    # O comentário = nome do link marca todas as rotas que saem por ele,
    # para o Netwatch ligar/desligar tudo de uma vez.
    for l in cfg.links:
        dis = "no" if l.ativo and not l.rota_pendente else "yes"
        vrf = f" vrf-interface={l.vrf}" if l.vrf else ""
        add(
            f"/ip route add dst-address=0.0.0.0/0 gateway={l.gw} routing-table={l.tabela} "
            f"distance={l.dist_link}{l.check} disabled={dis} comment={l.nome}"
        )
        add(
            f"/ip route add dst-address=0.0.0.0/0 gateway={l.gw} routing-table=main "
            f"distance={l.dist_main}{l.check} disabled={dis}{vrf} comment={l.nome}"
        )
    if cfg.failover and len(cfg.links) > 1:
        add("# Failover: cada tabela tem os outros links como reserva,")
        add("# senão o tráfego marcado para um link caído é descartado.")
        for l in cfg.links:
            dist = l.dist_link
            outros = sorted(
                (o for o in cfg.links if o is not l),
                key=lambda o: (o.dist_main, -o.velocidade),
            )
            for o in outros:
                dist += 1
                dis = "no" if o.ativo and not o.rota_pendente else "yes"
                add(
                    f"/ip route add dst-address=0.0.0.0/0 gateway={o.gw} "
                    f"routing-table={l.tabela} distance={dist}{o.check} "
                    f"disabled={dis} comment={o.nome}"
                )
    add("")

    nomes_root = dict(ROOT_SERVERS)
    testados = [l for l in cfg.links if l.ip_teste]
    if testados:
        add("# --- Netwatch ---")
        add("# A rota /32 do IP de teste fica na main (o Netwatch usa a main) e")
        add("# só sai pelo link testado; o blackhole impede que o teste 'vaze'")
        add("# por outro link quando este cair.")
        for l in testados:
            if l.ip_teste in nomes_root:
                add(f"# {l.nome} testa {nomes_root[l.ip_teste]} ({l.ip_teste})")
            dis = "no" if l.ativo else "yes"
            dis_rota = "no" if l.ativo and not l.rota_pendente else "yes"
            add(
                f"/ip route add dst-address={l.ip_teste}/32 gateway={l.gw} "
                f"routing-table=main distance=1 scope=10 disabled={dis_rota} "
                f"comment={_q('TESTE ' + l.nome)}"
            )
            add(
                f"/ip route add dst-address={l.ip_teste}/32 blackhole "
                f"routing-table=main distance=250 disabled={dis} "
                f"comment={_q('TESTE ' + l.nome + ' blackhole')}"
            )
            up = f'/ip route set [find comment="{l.nome}"] disabled=no'
            down = f'/ip route set [find comment="{l.nome}"] disabled=yes'
            add(
                f"/tool netwatch add type=simple host={l.ip_teste} interval={'30s' if cfg.perfil == 'leve' else '10s'} "
                f"timeout=1s disabled={dis} name={_q('TESTE ' + l.nome)} "
                f"up-script={_q(up)} down-script={_q(down)}"
            )
        add("")

    out.extend(_scripts_dinamicos(cfg))
    if cfg.firewall:
        out.extend(_firewall(cfg))
    return "\n".join(_compactar(out)) + "\n"


def _compactar(linhas: list[str]) -> list[str]:
    """Agrupa comandos seguidos do mesmo menu:
    '/ip route add a' + '/ip route add b' -> '/ip route' + 'add a' + 'add b'."""
    out, menu_atual = [], None
    for linha in linhas:
        if linha.startswith("/"):
            partes = linha.split(" ")
            for i, p in enumerate(partes):
                if p in ("add", "set") and all("=" not in x and "[" not in x for x in partes[:i]):
                    menu, cmd = " ".join(partes[:i]), " ".join(partes[i:])
                    if menu != menu_atual:
                        out.append(menu)
                        menu_atual = menu
                    out.append(cmd)
                    break
            else:
                out.append(linha)
                menu_atual = None
        else:
            if linha.startswith(":"):
                menu_atual = None
            out.append(linha)
    return out


def _usa_blackholes(cfg: Config) -> bool:
    return bool(cfg.firewall and cfg.firewall.get("blackholes", True))


def _redes_fora_do_pcc(cfg: Config) -> list[tuple[str, str]]:
    """Redes locais do usuário + não roteáveis (quando há blackholes), sem
    repetir nem incluir uma rede já coberta por outra da lista."""
    candidatas = [(r, "rede local") for r in cfg.redes_locais]
    if _usa_blackholes(cfg):
        candidatas += [(r, "não roteável: " + c) for r, c in NAO_ROTEAVEIS]
    redes = []
    for r, c in candidatas:
        net = ipaddress.ip_network(r, strict=False)
        if any(net.subnet_of(n) for n, _ in redes if n.version == net.version):
            continue
        redes = [(n, cc) for n, cc in redes if not (n.version == net.version and n.subnet_of(net))]
        redes.append((net, c))
    return [(str(n), c) for n, c in redes]


def _scripts_dinamicos(cfg: Config) -> list[str]:
    out: list[str] = []
    snat = cfg.nat != "nenhum" and cfg.snat_automatico
    pppoe = [l for l in cfg.links if l.tipo == "pppoe" and snat and not l.ip_wan]
    dhcp = [l for l in cfg.links if l.tipo == "dhcp"]
    if not pppoe and not dhcp:
        return out

    if pppoe:
        out.append("# --- PPPoE: src-nat automático com o IP recebido ---")
        out.append("# Fica gravado no perfil PPP. O RouterOS roda on-up a cada conexão (novo IP)")
        out.append("# e on-down ao cair: é por evento, não precisa de script nem scheduler.")
        for l in pppoe:
            perfil = f"PCC-{l.nome}"
            regra = f'[find comment="PCC SNAT {l.nome}"]'
            out.append(_se_nao_existe(
                f"/ppp profile find name={perfil}",
                f"/ppp profile add name={perfil} change-tcp-mss=yes"))
            # Escrito com chaves: o RouterOS guarda como código, sem escapes de $.
            # Lê o IP direto da interface (validado em hEX com RouterOS 7); o
            # :delay cobre o instante em que o IP ainda não está em /ip address.
            out.append(f"/ppp profile set [find name={perfil}] on-up={{")
            out.append("  :delay 2s")
            out.append(f'  :local a [/ip address get [find interface="{l.iface}" dynamic] address]')
            out.append('  :local ip [:pick $a 0 [:find $a "/"]]')
            out.append(f"  /ip firewall nat set {regra} to-addresses=$ip disabled=no")
            out.append(f'  :log info "PCC SNAT {l.nome} -> $ip"')
            out.append(f"}} on-down={{")
            out.append(f"  /ip firewall nat set {regra} disabled=yes")
            out.append(f'  :log info "PCC SNAT {l.nome} desativado"')
            out.append("}")
            out.append(f"/interface pppoe-client set [find name={l.iface}] profile={perfil}")
        out.append("")

    if dhcp:
        out.append("# --- DHCP: gateway das rotas e src-nat atualizados pelo dhcp-client ---")
        out.append("# Fica gravado no dhcp-client. O RouterOS roda o script ao pegar, renovar")
        out.append("# com mudança ou perder o lease: é por evento, não precisa de scheduler.")
        out.append("# add-default-route=no porque as rotas são as do PCC (comment=<link>).")
        for l in dhcp:
            linhas = [
                ":if ($bound=1) do={",
                # Reativa sempre: se o lease caiu e voltou antes do Netwatch
                # perceber, ninguém mais religaria as rotas.
                f'/ip route set [find comment="{l.nome}"] gateway=$"gateway-address" disabled=no',
                f'/ip route set [find comment="TESTE {l.nome}"] gateway=$"gateway-address" disabled=no',
            ]
            if snat and not l.ip_wan:
                linhas.append(
                    f'/ip firewall nat set [find comment="PCC SNAT {l.nome}"] '
                    f'to-addresses=$"lease-address" disabled=no')
            linhas.append("} else={")
            if snat and not l.ip_wan:
                linhas.append(f'/ip firewall nat set [find comment="PCC SNAT {l.nome}"] disabled=yes')
            linhas.append(f'/ip route set [find comment="{l.nome}"] disabled=yes')
            linhas.append("}")
            script = "; ".join(linhas).replace("{; ", "{ ").replace("; }", " }")
            out.append(_se_nao_existe(
                f"/ip dhcp-client find interface={l.iface}",
                f"/ip dhcp-client add interface={l.iface} disabled=no"))
            out.append(
                f"/ip dhcp-client set [find interface={l.iface}] add-default-route=no "
                f"use-peer-dns=yes script={_qs(script)}"
            )
        out.append("")
    return out


BANCOS_BR = [
    "www.itau.com.br", "internetpf.itau.com.br", "www.bb.com.br",
    "autoatendimento.bb.com.br", "www2.bancobrasil.com.br", "www.bradesco.com.br",
    "banco.bradesco", "www.santander.com.br", "www.caixa.gov.br",
    "internetbanking.caixa.gov.br", "www.nubank.com.br", "app.nubank.com.br",
    "www.bancointer.com.br", "www.sicredi.com.br", "www.sicoob.com.br",
    "www.c6bank.com.br", "www.btgpactual.com", "www.bancopan.com.br",
    "www.mercadopago.com.br", "www.picpay.com", "sso.acesso.gov.br",
]


def _destinos_fixos(cfg: "Config") -> dict | None:
    if not cfg.firewall:
        return None
    d = cfg.firewall.get("destinos_fixos")
    if not d:
        return None
    d = dict(d)
    if not d.get("link"):
        d["link"] = next(l.nome for l in cfg.links if l.ativo)
    if d.get("lista") is None:
        d["lista"] = list(BANCOS_BR)
    return d


# ICMP necessário (o resto é descartado): respostas e erros que o TCP/PMTUD
# precisam. Redirect (5), timestamp (13/14), router adv/sol (9/10),
# information (15/16), address mask (17/18) etc. caem no drop.
ICMP_ERROS = [
    ("0:0", "echo reply"),
    ("3:0", "net unreachable"),
    ("3:1", "host unreachable"),
    ("3:3", "port unreachable"),
    ("3:4", "fragmentation needed (PMTUD)"),
    ("3:13", "administratively prohibited"),
    ("11:0", "TTL exceeded (traceroute)"),
    ("12:0", "parameter problem"),
]


def _icmp(cfg: "Config") -> tuple[list[str], list[str], list[str]]:
    """Devolve (raw, input, forward) com as chains de ICMP."""
    fw = cfg.firewall
    wan, lan = cfg.lista_wan, cfg.lan_list
    raw, inp, fwd = [], [], []

    # RAW: só ICMP vindo da WAN; descarta tipos inúteis e limita o volume
    # antes de gastar connection tracking (ajuda o hEX durante flood).
    raw.append(
        f"/ip firewall raw add chain=prerouting action=jump jump-target=icmp-raw "
        f"in-interface-list={wan} protocol=icmp comment={_q('PCC RAW ICMP da WAN')}"
    )
    # Respostas e erros passam sem limite (monitoramento/ping da LAN); só o
    # echo-request vindo de fora é limitado.
    for opt, nome in ICMP_ERROS:
        raw.append(
            f"/ip firewall raw add chain=icmp-raw action=accept protocol=icmp "
            f"icmp-options={opt} comment={_q('PCC RAW ICMP ' + nome)}"
        )
    raw.append(
        f"/ip firewall raw add chain=icmp-raw action=accept protocol=icmp icmp-options=8:0 "
        f"limit={fw.get('icmp_limite_raw', '50,100:packet')} "
        f"comment={_q('PCC RAW ICMP echo request limitado')}"
    )
    raw.append(
        f"/ip firewall raw add chain=icmp-raw action=drop "
        f"comment={_q('PCC RAW ICMP resto/excesso')}"
    )

    # INPUT: o que o roteador responde/aceita.
    inp.append(
        f"/ip firewall filter add chain=input action=jump jump-target=icmp-in "
        f"protocol=icmp comment={_q('PCC IN ICMP')}"
    )
    for opt, nome in ICMP_ERROS:
        inp.append(
            f"/ip firewall filter add chain=icmp-in action=accept protocol=icmp "
            f"icmp-options={opt} comment={_q('PCC ICMP-IN ' + nome)}"
        )
    inp.append(
        f"/ip firewall filter add chain=icmp-in action=accept protocol=icmp icmp-options=8:0 "
        f"in-interface-list={lan} comment={_q('PCC ICMP-IN ping da LAN')}"
    )
    inp.append(
        f"/ip firewall filter add chain=icmp-in action=accept protocol=icmp icmp-options=8:0 "
        f"limit={fw.get('icmp_limite_wan', '5,10:packet')} "
        f"comment={_q('PCC ICMP-IN ping da WAN limitado')}"
    )
    inp.append(f"/ip firewall filter add chain=icmp-in action=drop comment={_q('PCC ICMP-IN resto')}")

    # FORWARD: ping só sai da LAN; da WAN para dentro só erros/respostas.
    fwd.append(
        f"/ip firewall filter add chain=forward action=jump jump-target=icmp-fwd "
        f"protocol=icmp comment={_q('PCC FWD ICMP')}"
    )
    for opt, nome in ICMP_ERROS:
        fwd.append(
            f"/ip firewall filter add chain=icmp-fwd action=accept protocol=icmp "
            f"icmp-options={opt} comment={_q('PCC ICMP-FWD ' + nome)}"
        )
    fwd.append(
        f"/ip firewall filter add chain=icmp-fwd action=accept protocol=icmp icmp-options=8:0 "
        f"in-interface-list={lan} comment={_q('PCC ICMP-FWD ping da LAN')}"
    )
    fwd.append(f"/ip firewall filter add chain=icmp-fwd action=drop comment={_q('PCC ICMP-FWD resto')}")
    return raw, inp, fwd


BOGONS = [
    "0.0.0.0/8", "127.0.0.0/8", "169.254.0.0/16", "192.0.0.0/24", "192.0.2.0/24",
    "198.18.0.0/15", "198.51.100.0/24", "203.0.113.0/24", "224.0.0.0/4", "240.0.0.0/4",
]
# Redes que nunca devem sair pela rota default. Multicast (224/4) fica de fora
# para não atrapalhar IGMP/PIM.
NAO_ROTEAVEIS = [
    ("0.0.0.0/8", "RFC 1122 'esta rede'"),
    ("10.0.0.0/8", "RFC 1918"),
    ("100.64.0.0/10", "RFC 6598 CGNAT"),
    ("127.0.0.0/8", "loopback"),
    ("169.254.0.0/16", "link-local"),
    ("172.16.0.0/12", "RFC 1918"),
    ("192.0.0.0/24", "IETF protocol assignments"),
    ("192.0.2.0/24", "TEST-NET-1"),
    ("192.88.99.0/24", "6to4 relay (obsoleto)"),
    ("192.168.0.0/16", "RFC 1918"),
    ("198.18.0.0/15", "benchmarking"),
    ("198.51.100.0/24", "TEST-NET-2"),
    ("203.0.113.0/24", "TEST-NET-3"),
    ("240.0.0.0/4", "reservado"),
]

PRIVADOS = ["10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10"]


def _firewall(cfg: Config) -> list[str]:
    fw = cfg.firewall
    wan, lan = cfg.lista_wan, cfg.lan_list
    out: list[str] = []
    add = out.append
    leve = cfg.perfil == "leve"
    nomes = {l.nome: l for l in cfg.links}

    add("# ======================================================================")
    add("# FIREWALL PADRÃO (bloqueia tudo que não foi liberado)")
    add("# ATENÇÃO: importe conectado pela LAN. Acesso ao roteador pela WAN só")
    add("# pelas portas de 'portas_router'. Regras são adicionadas no FIM de cada")
    add("# chain: revise a ordem se o roteador já tiver firewall (ex.: defconf).")
    add("# ======================================================================")
    add("")

    add("# --- RAW: descarta cedo, sem gastar connection tracking ---")
    for rede in BOGONS:
        add(f"/ip firewall address-list add list=PCC-BOGONS address={rede} comment=bogon")
    if fw.get("bloquear_privados_wan"):
        for rede in PRIVADOS:
            add(f"/ip firewall address-list add list=PCC-BOGONS address={rede} comment=privado")
    fixo = _destinos_fixos(cfg)
    if fixo and fixo["lista"]:
        add("# Destinos fixos: o RouterOS resolve os domínios e mantém os IPs. Bancos")
        add("# usam CDN e vários subdomínios: REVISE e COMPLETE esta lista (domínio")
        add("# ou bloco de IP). A regra de mangle 'PCC destinos fixos' liga/desliga.")
        for dest in fixo["lista"]:
            add(f"/ip firewall address-list add list=PCC-FIXO address={dest}")
    usa_icmp = fw.get("icmp", True)
    icmp_raw, icmp_in, icmp_fwd = _icmp(cfg) if usa_icmp else ([], [], [])
    lista = fw.get("lista_bloqueio")
    if lista:
        add(
            f"/ip firewall raw add chain=prerouting action=drop in-interface-list={wan} "
            f"src-address-list={lista} comment={_q('PCC RAW lista ' + lista)}"
        )
    add(
        f"/ip firewall raw add chain=prerouting action=drop in-interface-list={wan} "
        f"src-address-list=PCC-BOGONS comment={_q('PCC RAW bogons da WAN')}"
    )
    out.extend(icmp_raw)
    if not leve:
        add(
            f"/ip firewall raw add chain=prerouting action=drop protocol=tcp port=0 "
            f"comment={_q('PCC RAW TCP porta 0')}"
        )
        add(
            f"/ip firewall raw add chain=prerouting action=drop protocol=udp port=0 "
            f"comment={_q('PCC RAW UDP porta 0')}"
        )
    add("")

    if fw.get("blackholes", True):
        add("# --- Blackholes para redes não roteáveis (distance=254) ---")
        add("# Rotas conectadas, estáticas e de VPN/OSPF/BGP para esses ranges têm")
        add("# distância menor e continuam valendo. O que não tiver rota cai aqui em")
        add("# vez de vazar pela default para a operadora. Elas também ficam fora do PCC.")
        for rede, coment in NAO_ROTEAVEIS:
            add(
                f"/ip route add dst-address={rede} blackhole distance=254 "
                f"comment={_q('PCC blackhole ' + coment)}"
            )
        add("")

    add("# --- INPUT: o que pode falar com o roteador ---")
    add("/ip firewall filter add chain=input action=accept connection-state=established,related,untracked comment=\"PCC IN estabelecidas\"")
    add("/ip firewall filter add chain=input action=drop connection-state=invalid comment=\"PCC IN inválidas\"")
    out.extend(icmp_in)
    add(f"/ip firewall filter add chain=input action=accept in-interface-list={lan} comment=\"PCC IN LAN\"")
    for r in fw.get("portas_router", []):
        proto = str(r.get("proto", "tcp")).lower()
        origem = f" src-address-list={r['origem']}" if r.get("origem") else ""
        coment = r.get("comentario") or f"{proto}/{r['porta']}"
        add(
            f"/ip firewall filter add chain=input action=accept in-interface-list={wan} "
            f"protocol={proto} dst-port={r['porta']}{origem} comment={_q('PCC IN ' + coment)}"
        )
    add(f"/ip firewall filter add chain=input action=drop comment=\"PCC IN bloqueia o resto\"")
    add("")

    encaminhamentos = fw.get("encaminhamentos", []) if fw.get("dstnat_ativo") else []
    if encaminhamentos:
        add("# --- DSTNAT: encaminhamento de portas ---")
        for r in encaminhamentos:
            proto = str(r.get("proto", "tcp")).lower()
            # Padrão: qualquer WAN; a simetria do mangle devolve pelo mesmo link.
            entrada = (
                f"in-interface={nomes[r['link']].iface}" if r.get("link")
                else f"in-interface-list={wan}"
            )
            entrada += " dst-address-type=local"
            para_porta = f" to-ports={r['para_porta']}" if r.get("para_porta") else ""
            coment = r.get("comentario") or f"{proto}/{r['porta']} para {r['para']}"
            add(
                f"/ip firewall nat add chain=dstnat action=dst-nat {entrada} protocol={proto} "
                f"dst-port={r['porta']} to-addresses={r['para']}{para_porta} "
                f"comment={_q('PCC DSTNAT ' + coment)}"
            )
        add("")

    add("# --- FORWARD: o firewall do tráfego que passa pelo roteador ---")
    add("# Sem FastTrack: ele pula o mangle e quebraria o PCC.")
    if fw.get("anti_vazamento", True):
        add("# Anti-vazamento: se nenhuma regra de srcnat pegou a conexão (src-nat")
        add("# desativado, masquerade removido, ordem errada), os pacotes sairiam pela")
        add("# WAN com a origem privada da LAN (192.168.x), expondo o endereçamento")
        add("# interno. O blackhole não cobre isso porque age pelo DESTINO, que é público.")
        add("# O srcnat só é decidido no postrouting, DEPOIS do forward: por isso a regra")
        add("# olha conexões já estabelecidas (connection-nat-state já preenchido) e fica")
        add("# antes do accept de estabelecidas. No pior caso só o 1º pacote escapa.")
        add("# - respostas de portas encaminhadas (dstnat) não têm srcnat e são liberadas;")
        add("# - tráfego para túnel IPsec (ipsec-policy=out,ipsec) não é NATeado e fica de fora;")
        add("# - só origens privadas/CGNAT: bloco público roteado na LAN não é afetado.")
        for rede in PRIVADOS:
            add(f"/ip firewall address-list add list=PCC-PRIVADO address={rede}")
        add(
            f"/ip firewall filter add chain=forward action=accept out-interface-list={wan} "
            f"connection-state=established,related connection-nat-state=dstnat "
            f"comment={_q('PCC FWD anti-vazamento: respostas de dstnat')}"
        )
        add(
            f"/ip firewall filter add chain=forward action=drop out-interface-list={wan} "
            f"connection-state=established,related connection-nat-state=!srcnat "
            f"src-address-list=PCC-PRIVADO ipsec-policy=out,none "
            f"comment={_q('PCC FWD anti-vazamento: privado sem NAT')}"
        )
    add("/ip firewall filter add chain=forward action=accept connection-state=established,related,untracked comment=\"PCC FWD estabelecidas\"")
    add("/ip firewall filter add chain=forward action=drop connection-state=invalid comment=\"PCC FWD inválidas\"")
    out.extend(icmp_fwd)
    add(
        f"/ip firewall filter add chain=forward action=accept in-interface-list={lan} "
        f"out-interface-list={wan} comment=\"PCC FWD LAN para internet\""
    )
    if fw.get("lan_para_lan", True):
        add(
            f"/ip firewall filter add chain=forward action=accept in-interface-list={lan} "
            f"out-interface-list={lan} comment=\"PCC FWD entre redes da LAN\""
        )
    if encaminhamentos:
        add(
            f"/ip firewall filter add chain=forward action=accept connection-nat-state=dstnat "
            f"in-interface-list={wan} comment=\"PCC FWD portas encaminhadas\""
        )
    add(f"/ip firewall filter add chain=forward action=drop comment=\"PCC FWD bloqueia o resto\"")
    add("")
    return out


# --------------------------------------------------------------------------
# Entrada de dados
# --------------------------------------------------------------------------

def _pergunta(texto: str, padrao: str = "") -> str:
    sufixo = f" [{padrao}]" if padrao else ""
    resp = input(f"{texto}{sufixo}: ").strip()
    return resp or padrao


def _pergunta_num(texto: str, padrao: str, tipo=float):
    while True:
        try:
            valor = tipo(_pergunta(texto, padrao).replace(",", "."))
            if valor > 0:
                return valor
        except ValueError:
            pass
        print("  Valor inválido, informe um número maior que zero.")


def interativo() -> Config:
    print("Gerador de Load Balance PCC para MikroTik (RouterOS v7)")
    n = _pergunta_num("Quantos links", "2", int)
    links = []
    for i in range(1, n + 1):
        print(f"\nLink {i}:")
        nome = _pergunta("  Nome (sem espaços)", f"LINK{i}")
        iface = _pergunta("  Interface ou PPPoE", f"ether{i}")
        tipo_padrao = "pppoe" if "pppoe" in iface.lower() else "estatico"
        tipo = _pergunta("  Tipo (estatico/pppoe/dhcp)", tipo_padrao)
        gateway = _pergunta("  Gateway IP (vazio em PPPoE; em DHCP o script preenche)")
        ip_teste = _pergunta("  IP de teste do Netwatch (vazio = root server automático, 'nenhum' = sem)")
        ativo = _pergunta("  Ativo? (yes/no)", "yes")
        vel = _pergunta_num("  Velocidade em Mbps", "100")
        dist_main = _pergunta_num("  Distância na tabela main", str(i), int)
        links.append(Link.from_dict(dict(
            nome=nome, iface=iface, tipo=tipo, gateway=gateway, ip_teste=ip_teste,
            ativo=ativo, velocidade=vel, dist_main=dist_main,
        )))
    redes = _pergunta("\nRedes locais a excluir do PCC, separadas por vírgula (opcional)")
    nat = _pergunta("NAT por lista de interfaces, por interface ou nenhum (lista/interface/nenhum)", "lista")
    fw = _pergunta("Gerar firewall padrão (RAW, input e forward)? (yes/no)", "no")
    return Config(
        links=links,
        redes_locais=[r.strip() for r in redes.split(",") if r.strip()],
        nat=_modo_nat(nat),
        firewall=_firewall_cfg(fw.lower() in ("yes", "y", "sim", "s")),
    )


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--config", help="arquivo JSON com os links (veja exemplo.json)")
    p.add_argument("--output", "-o", default="generated_script.rsc", help="arquivo .rsc de saída ('-' = tela)")
    p.add_argument("--preview", action="store_true", help="só mostra a distribuição dos buckets")
    p.add_argument("--calc", nargs="+", type=float, metavar="MBPS", help="só calcula buckets para estas velocidades")
    p.add_argument("--max-buckets", type=int, help="máximo de buckets (padrão 32)")
    p.add_argument("--tolerancia", type=float, help="erro aceitável por link, em pontos percentuais (padrão 1.0)")
    p.add_argument("--classificador", choices=PCC_CLASSIFIERS, help="classificador do PCC (padrão both-addresses)")
    p.add_argument("--nat", choices=("lista", "interface", "nenhum"), help="modo do NAT (padrão lista)")
    p.add_argument("--perfil", choices=tuple(PERFIS), help="completo (padrão) ou leve, para caixas pequenas")
    p.add_argument("--firewall", action="store_true", help="gera o firewall padrão mesmo sem 'firewall' no JSON")
    a = p.parse_args(argv)

    if a.calc:
        links = [Link(nome=f"LINK{i}", iface=f"ether{i}", velocidade=v) for i, v in enumerate(a.calc, 1)]
        cfg = Config(links=links)
    elif a.config:
        with open(a.config, encoding="utf-8") as f:
            cfg = Config.from_dict(json.load(f))
    else:
        cfg = interativo()

    if a.perfil:
        cfg.perfil = a.perfil
        if not a.max_buckets:
            cfg.max_buckets = PERFIS[a.perfil]["max_buckets"]
        if a.tolerancia is None:
            cfg.tolerancia = PERFIS[a.perfil]["tolerancia"]
    if a.max_buckets:
        cfg.max_buckets = a.max_buckets
    if a.tolerancia is not None:
        cfg.tolerancia = a.tolerancia
    if a.classificador:
        cfg.classificador = a.classificador
    if a.nat:
        cfg.nat = a.nat
    if a.firewall and not cfg.firewall:
        cfg.firewall = _firewall_cfg(True)

    erros = validar(cfg)
    if erros:
        print("Erros na configuração:\n  - " + "\n  - ".join(erros), file=sys.stderr)
        return 1

    # Com '-o -' o script vai para a tela: o resumo vai para stderr para não
    # sujar o .rsc (o script já traz o resumo comentado).
    print(resumo(cfg), file=sys.stderr if a.output == "-" and not (a.calc or a.preview) else sys.stdout)
    if a.calc or a.preview:
        return 0

    script = gerar_script(cfg)
    if a.output == "-":
        sys.stdout.write(script)
    else:
        with open(a.output, "w", encoding="utf-8") as f:
            f.write(script)
        print(f"\nScript gerado em '{a.output}'.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
