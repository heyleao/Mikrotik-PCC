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
    buckets: int = field(default=0, compare=False)

    @property
    def gw(self) -> str:
        return self.gateway or self.iface

    @property
    def check(self) -> str:
        # check-gateway=ping só faz sentido com gateway IP; em PPPoE a rota
        # já cai sozinha quando a interface cai.
        return " check-gateway=ping" if self.gateway else ""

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
        )


@dataclass
class Config:
    links: list[Link]
    lan_list: str = "LAN"
    redes_locais: list[str] = field(default_factory=list)
    classificador: str = "both-addresses"
    max_buckets: int = 32
    tolerancia: float = 1.0
    nat: bool = True
    failover: bool = True

    @classmethod
    def from_dict(cls, d: dict) -> "Config":
        return cls(
            links=[Link.from_dict(x) for x in d["links"]],
            lan_list=d.get("lan_list", "LAN"),
            redes_locais=list(d.get("redes_locais", [])),
            classificador=d.get("classificador", "both-addresses"),
            max_buckets=int(d.get("max_buckets", 32)),
            tolerancia=float(d.get("tolerancia", 1.0)),
            nat=bool(d.get("nat", True)),
            failover=bool(d.get("failover", True)),
        )


def validar(cfg: Config) -> list[str]:
    erros = []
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
        add(f"/routing table add disabled=no fib name={l.nome}")
    add("")

    if cfg.redes_locais:
        add("# --- Redes locais (não entram no balanceamento) ---")
        for rede in cfg.redes_locais:
            add(f"/ip firewall address-list add list=PCC-LOCAL address={rede}")
        add("")

    add("# --- Mangle: conexões que entram por cada WAN voltam pela mesma WAN ---")
    for l in cfg.links:
        dis = "no" if l.ativo else "yes"
        add(
            f"/ip firewall mangle add chain=prerouting action=mark-connection "
            f"in-interface={l.iface} connection-state=new connection-mark=no-mark "
            f"new-connection-mark={l.nome} passthrough=yes disabled={dis} "
            f"comment={_q('PCC entrada ' + l.nome)}"
        )
    add("")

    add(f"# --- Mangle: PCC da LAN ({total} buckets, classificador {cfg.classificador}) ---")
    local = " dst-address-list=!PCC-LOCAL" if cfg.redes_locais else ""
    offset = 0
    for l in ativos:
        for b in range(l.buckets):
            add(
                f"/ip firewall mangle add chain=prerouting action=mark-connection "
                f"in-interface-list={cfg.lan_list} connection-state=new "
                f"connection-mark=no-mark dst-address-type=!local{local} "
                f"per-connection-classifier={cfg.classificador}:{total}/{offset} "
                f"new-connection-mark={l.nome} passthrough=yes "
                f"comment={_q(f'PCC {l.nome} bucket {b + 1}/{l.buckets}')}"
            )
            offset += 1
    add("")

    add("# --- Mangle: marcação de rota ---")
    for l in cfg.links:
        dis = "no" if l.ativo else "yes"
        add(
            f"/ip firewall mangle add chain=prerouting action=mark-routing "
            f"in-interface-list={cfg.lan_list} connection-mark={l.nome} "
            f"new-routing-mark={l.nome} passthrough=no disabled={dis} "
            f"comment={_q('PCC rota LAN ' + l.nome)}"
        )
        add(
            f"/ip firewall mangle add chain=output action=mark-routing "
            f"connection-mark={l.nome} new-routing-mark={l.nome} passthrough=no "
            f"disabled={dis} comment={_q('PCC rota router ' + l.nome)}"
        )
    add("")

    if cfg.nat:
        add("# --- NAT ---")
        for l in cfg.links:
            add(
                f"/ip firewall nat add chain=srcnat action=masquerade "
                f"out-interface={l.iface} comment={_q('PCC NAT ' + l.nome)}"
            )
        add("")

    add("# --- Rotas ---")
    # O comentário = nome do link marca todas as rotas que saem por ele,
    # para o Netwatch ligar/desligar tudo de uma vez.
    for l in cfg.links:
        dis = "no" if l.ativo else "yes"
        vrf = f" vrf-interface={l.vrf}" if l.vrf else ""
        add(
            f"/ip route add dst-address=0.0.0.0/0 gateway={l.gw} routing-table={l.nome} "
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
                dis = "no" if o.ativo else "yes"
                add(
                    f"/ip route add dst-address=0.0.0.0/0 gateway={o.gw} "
                    f"routing-table={l.nome} distance={dist}{o.check} "
                    f"disabled={dis} comment={o.nome}"
                )
    add("")

    testados = [l for l in cfg.links if l.ip_teste]
    if testados:
        add("# --- Netwatch ---")
        add("# A rota /32 do IP de teste fica na main (o Netwatch usa a main) e")
        add("# só sai pelo link testado; o blackhole impede que o teste 'vaze'")
        add("# por outro link quando este cair.")
        for l in testados:
            dis = "no" if l.ativo else "yes"
            add(
                f"/ip route add dst-address={l.ip_teste}/32 gateway={l.gw} "
                f"routing-table=main distance=1 scope=10 disabled={dis} "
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
                f"/tool netwatch add type=simple host={l.ip_teste} interval=10s "
                f"timeout=1s disabled={dis} name={_q('TESTE ' + l.nome)} "
                f"up-script={_q(up)} down-script={_q(down)}"
            )
        add("")

    return "\n".join(out) + "\n"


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
        gateway = _pergunta("  Gateway IP (vazio para PPPoE/usar a interface)")
        ip_teste = _pergunta("  IP de teste do Netwatch (um diferente por link, vazio = sem)")
        ativo = _pergunta("  Ativo? (yes/no)", "yes")
        vel = _pergunta_num("  Velocidade em Mbps", "100")
        dist_main = _pergunta_num("  Distância na tabela main", str(i), int)
        links.append(Link.from_dict(dict(
            nome=nome, iface=iface, gateway=gateway, ip_teste=ip_teste,
            ativo=ativo, velocidade=vel, dist_main=dist_main,
        )))
    redes = _pergunta("\nRedes locais a excluir do PCC, separadas por vírgula (opcional)")
    return Config(
        links=links,
        redes_locais=[r.strip() for r in redes.split(",") if r.strip()],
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
    a = p.parse_args(argv)

    if a.calc:
        links = [Link(nome=f"LINK{i}", iface=f"ether{i}", velocidade=v) for i, v in enumerate(a.calc, 1)]
        cfg = Config(links=links)
    elif a.config:
        with open(a.config, encoding="utf-8") as f:
            cfg = Config.from_dict(json.load(f))
    else:
        cfg = interativo()

    if a.max_buckets:
        cfg.max_buckets = a.max_buckets
    if a.tolerancia is not None:
        cfg.tolerancia = a.tolerancia
    if a.classificador:
        cfg.classificador = a.classificador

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
