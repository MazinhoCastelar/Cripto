#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Monitor de criptomoedas (CoinMarketCap, convert=BRL) com alertas no WhatsApp.

Variáveis de ambiente:
    CMC_API_KEY            (obrigatória) chave da API da CoinMarketCap
    WHATSAPP_WEBHOOK_URL   (opcional)    URL do webhook (n8n/Make/API HTTP).
                                         Se vazia, roda em modo simulação (print).
    WHATSAPP_WEBHOOK_TOKEN (opcional)    Token enviado como "Authorization: Bearer ..."
    CALLMEBOT_PHONE        (opcional)    Seu número com DDI, sem "+" (ex.: 5513999999999)
    CALLMEBOT_APIKEY       (opcional)    Chave recebida do CallMeBot (envio gratuito)
                                         Se CALLMEBOT_* estiverem definidas, têm prioridade
                                         sobre o webhook.

Uso:
    python monitor_cripto.py --testar-envio   # só testa o envio de WhatsApp e sai
    python monitor_cripto.py --uma-vez        # roda UM ciclo de verificação e sai
    python monitor_cripto.py                  # loop contínuo a cada 15 minutos
"""

import argparse
import json
import logging
import os
import sys
import tempfile
import time
from datetime import datetime

import requests

# =============================================================================
# CONFIGURAÇÃO — edite aqui
# =============================================================================

# Regras padrão (em %, valores positivos). Variação de 24h.
QUEDA_PADRAO = 5.0   # alerta se variação 24h <= -5%
ALTA_PADRAO = 8.0    # alerta se variação 24h >= +8%

# Símbolos monitorados. Para regras diferentes por moeda, use um dict
# com "queda" e/ou "alta"; o que faltar usa o padrão acima.
ATIVOS = {
    "BTC": {},
    "ETH": {},
    "SOL": {"queda": 7.0, "alta": 10.0},
    "XRP": {},
}

INTERVALO_SEGUNDOS = 900        # 15 minutos
COOLDOWN_HORAS = 4              # intervalo mínimo entre alertas repetidos (por moeda e direção)
ARQUIVO_ESTADO = "estado.json"
TIMEOUT_HTTP = 20               # segundos

CMC_URL = "https://pro-api.coinmarketcap.com/v2/cryptocurrency/quotes/latest"

# =============================================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("monitor_cripto")


# ----------------------------------------------------------------------------
# Estado (anti-repetição)
# ----------------------------------------------------------------------------
def carregar_estado(caminho=ARQUIVO_ESTADO):
    """Lê o estado.json. Se não existir ou estiver corrompido, começa vazio."""
    try:
        with open(caminho, "r", encoding="utf-8") as f:
            dados = json.load(f)
            return dados if isinstance(dados, dict) else {}
    except FileNotFoundError:
        return {}
    except (json.JSONDecodeError, OSError) as e:
        log.warning("Não consegui ler %s (%s). Começando com estado vazio.", caminho, e)
        return {}


def salvar_estado(estado, caminho=ARQUIVO_ESTADO):
    """Grava o estado de forma atômica (evita arquivo corrompido se cair no meio)."""
    try:
        pasta = os.path.dirname(os.path.abspath(caminho))
        with tempfile.NamedTemporaryFile(
            "w", dir=pasta, delete=False, encoding="utf-8", suffix=".tmp"
        ) as tmp:
            json.dump(estado, tmp, ensure_ascii=False, indent=2)
            tmp_nome = tmp.name
        os.replace(tmp_nome, caminho)
    except OSError as e:
        log.error("Falha ao salvar estado: %s", e)


def em_cooldown(estado, simbolo, direcao, agora):
    """True se já enviamos alerta dessa moeda/direção dentro do cooldown."""
    ultimo = estado.get(simbolo, {}).get(direcao)
    if ultimo is None:
        return False
    return (agora - float(ultimo)) < COOLDOWN_HORAS * 3600


def registrar_alerta(estado, simbolo, direcao, agora):
    estado.setdefault(simbolo, {})[direcao] = agora


# ----------------------------------------------------------------------------
# WhatsApp
# ----------------------------------------------------------------------------
def enviar_whatsapp(mensagem):
    """
    Envia a mensagem para o webhook configurado em WHATSAPP_WEBHOOK_URL.
    Sem URL configurada: modo simulação (apenas imprime).

    O corpo enviado é JSON: {"mensagem": "...", "message": "...", "text": "..."}
    (três chaves com o mesmo texto para facilitar o mapeamento no n8n/Make;
    ajuste o payload abaixo se sua API exigir outro formato, ex.: número de destino).

    Retorna True se "enviou" (ou simulou) com sucesso, False se falhou.
    """
    # --- Opção gratuita: CallMeBot (envia para o seu próprio WhatsApp) ---
    telefone = os.environ.get("CALLMEBOT_PHONE", "").strip()
    chave_cmb = os.environ.get("CALLMEBOT_APIKEY", "").strip()
    if telefone and chave_cmb:
        try:
            resp = requests.get(
                "https://api.callmebot.com/whatsapp.php",
                params={"phone": telefone, "text": mensagem, "apikey": chave_cmb},
                timeout=TIMEOUT_HTTP,
            )
            resp.raise_for_status()
            log.info("WhatsApp enviado via CallMeBot (HTTP %s).", resp.status_code)
            return True
        except requests.RequestException as e:
            log.error("Falha ao enviar WhatsApp via CallMeBot: %s", e)
            return False

    # --- Opção webhook (n8n/Make/API HTTP) ---
    url = os.environ.get("WHATSAPP_WEBHOOK_URL", "").strip()

    if not url:
        print("\n[SIMULAÇÃO WHATSAPP] (nenhum envio configurado)")
        print(mensagem)
        print("-" * 50)
        return True

    headers = {"Content-Type": "application/json"}
    token = os.environ.get("WHATSAPP_WEBHOOK_TOKEN", "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"

    payload = {"mensagem": mensagem, "message": mensagem, "text": mensagem}

    try:
        resp = requests.post(url, json=payload, headers=headers, timeout=TIMEOUT_HTTP)
        resp.raise_for_status()
        log.info("WhatsApp enviado (HTTP %s).", resp.status_code)
        return True
    except requests.RequestException as e:
        log.error("Falha ao enviar WhatsApp: %s", e)
        return False


# ----------------------------------------------------------------------------
# CoinMarketCap
# ----------------------------------------------------------------------------
def buscar_cotacoes(simbolos, api_key):
    """
    Consulta a CMC e devolve {simbolo: {"preco": float, "var_24h": float}}.
    Levanta requests.RequestException em erros de rede/HTTP.
    """
    headers = {"Accept": "application/json", "X-CMC_PRO_API_KEY": api_key}
    params = {"symbol": ",".join(simbolos), "convert": "BRL"}

    resp = requests.get(CMC_URL, headers=headers, params=params, timeout=TIMEOUT_HTTP)
    resp.raise_for_status()
    corpo = resp.json()

    status = corpo.get("status", {})
    if status.get("error_code", 0) != 0:
        raise requests.RequestException(
            f"Erro da API CMC {status.get('error_code')}: {status.get('error_message')}"
        )

    dados = corpo.get("data", {})
    resultado = {}
    for simbolo in simbolos:
        item = dados.get(simbolo)
        # Na v2, cada símbolo pode vir como lista (símbolos duplicados). Pega o primeiro.
        if isinstance(item, list):
            item = item[0] if item else None
        if not item:
            log.warning("Símbolo %s não retornado pela API.", simbolo)
            continue
        try:
            cotacao = item["quote"]["BRL"]
            resultado[simbolo] = {
                "preco": float(cotacao["price"]),
                "var_24h": float(cotacao["percent_change_24h"]),
            }
        except (KeyError, TypeError, ValueError) as e:
            log.warning("Dados incompletos para %s: %s", simbolo, e)
    return resultado


# ----------------------------------------------------------------------------
# Regras
# ----------------------------------------------------------------------------
def formatar_brl(valor):
    texto = f"{valor:,.2f}"  # 1,234,567.89
    return "R$ " + texto.replace(",", "X").replace(".", ",").replace("X", ".")


def avaliar_regras(simbolo, var_24h):
    """Devolve 'queda', 'alta' ou None conforme as regras da moeda."""
    cfg = ATIVOS.get(simbolo, {})
    limite_queda = cfg.get("queda", QUEDA_PADRAO)
    limite_alta = cfg.get("alta", ALTA_PADRAO)

    if var_24h <= -abs(limite_queda):
        return "queda", limite_queda
    if var_24h >= abs(limite_alta):
        return "alta", limite_alta
    return None, None


def montar_mensagem(simbolo, direcao, preco, var_24h, limite):
    emoji = "🔻" if direcao == "queda" else "🚀"
    titulo = "QUEDA" if direcao == "queda" else "ALTA"
    return (
        f"{emoji} ALERTA DE {titulo}: {simbolo}\n"
        f"Variação 24h: {var_24h:+.2f}% (limite: {limite:.1f}%)\n"
        f"Preço atual: {formatar_brl(preco)}\n"
        f"{datetime.now():%d/%m/%Y %H:%M}"
    )


# ----------------------------------------------------------------------------
# Ciclo de verificação
# ----------------------------------------------------------------------------
def verificar_uma_vez(api_key):
    """Executa uma rodada: busca cotações, avalia regras e envia alertas."""
    simbolos = list(ATIVOS.keys())
    try:
        cotacoes = buscar_cotacoes(simbolos, api_key)
    except (requests.RequestException, ValueError) as e:
        log.error("Falha ao consultar a CoinMarketCap: %s", e)
        return

    estado = carregar_estado()
    agora = time.time()
    mudou = False

    for simbolo, info in cotacoes.items():
        preco, var = info["preco"], info["var_24h"]
        log.info("%s: %s | 24h: %+.2f%%", simbolo, formatar_brl(preco), var)

        direcao, limite = avaliar_regras(simbolo, var)
        if direcao is None:
            continue

        if em_cooldown(estado, simbolo, direcao, agora):
            log.info("%s (%s): em cooldown, alerta ignorado.", simbolo, direcao)
            continue

        mensagem = montar_mensagem(simbolo, direcao, preco, var, limite)
        if enviar_whatsapp(mensagem):
            registrar_alerta(estado, simbolo, direcao, agora)
            mudou = True
        else:
            log.warning("%s: envio falhou; tentarei de novo no próximo ciclo.", simbolo)

    if mudou:
        salvar_estado(estado)


def loop_continuo(api_key):
    log.info(
        "Monitorando %s a cada %d s (cooldown: %dh). Ctrl+C para parar.",
        ", ".join(ATIVOS), INTERVALO_SEGUNDOS, COOLDOWN_HORAS,
    )
    while True:
        try:
            verificar_uma_vez(api_key)
        except Exception as e:  # rede de segurança: o loop nunca deve morrer
            log.exception("Erro inesperado no ciclo: %s", e)
        time.sleep(INTERVALO_SEGUNDOS)


# ----------------------------------------------------------------------------
# Main
# ----------------------------------------------------------------------------
def main():
    parser = argparse.ArgumentParser(description="Monitor de criptomoedas com alertas no WhatsApp")
    parser.add_argument("--testar-envio", action="store_true",
                        help="envia uma mensagem de teste pelo WhatsApp e sai")
    parser.add_argument("--uma-vez", action="store_true",
                        help="executa apenas um ciclo de verificação e sai")
    args = parser.parse_args()

    if args.testar_envio:
        ok = enviar_whatsapp("✅ Teste do monitor de criptomoedas: envio funcionando!")
        sys.exit(0 if ok else 1)

    api_key = os.environ.get("CMC_API_KEY", "").strip()
    if not api_key:
        log.error("Variável de ambiente CMC_API_KEY não definida.")
        sys.exit(1)

    try:
        if args.uma_vez:
            verificar_uma_vez(api_key)
        else:
            loop_continuo(api_key)
    except KeyboardInterrupt:
        log.info("Encerrado pelo usuário.")


if __name__ == "__main__":
    main()
