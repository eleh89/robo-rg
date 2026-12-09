"""
Monitor ALL Accor Limitless Experiences - Roland-Garros
Envia alertas pelo Telegram quando surgem experiencias novas ou quando
alguma muda de situacao (ex.: esgotado -> disponivel).

Variaveis de ambiente (GitHub Secrets):
  TELEGRAM_TOKEN    -> token do bot (obrigatorio)
  TELEGRAM_CHAT_ID  -> opcional; se ausente, o robo descobre pelo /start
Variavel opcional:
  MODO=diagnostico  -> envia ao Telegram um relatorio do que o robo enxerga
"""

import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone, timedelta

from playwright.sync_api import sync_playwright

# ----------------------------------------------------------------------
# CONFIGURACAO
# ----------------------------------------------------------------------
BASE = "https://limitlessexperiences.accor.com"

# Paginas de listagem monitoradas
PAGINAS = [
    f"{BASE}/roland-garros",
    f"{BASE}/passion-sports",
]

# Paises: a forma como o site troca de pais ainda precisa ser confirmada
# no modo diagnostico. Enquanto isso, cada pais usa o idioma/regiao do
# navegador. Se descobrirmos um parametro de URL ou cookie, ajusta-se aqui.
PAISES = {
    "BR": {"bandeira": "🇧🇷", "locale": "pt-BR", "tz": "America/Sao_Paulo"},
    "US": {"bandeira": "🇺🇸", "locale": "en-US", "tz": "America/New_York"},
    "FR": {"bandeira": "🇫🇷", "locale": "fr-FR", "tz": "Europe/Paris"},
    "GB": {"bandeira": "🇬🇧", "locale": "en-GB", "tz": "Europe/London"},
}

# Palavras que identificam Roland-Garros
FILTRO_RG = re.compile(r"roland[\s\-_]*garros|philippe[\s\-]*chatrier|suzanne[\s\-]*lenglen", re.I)

# Classificacao da situacao pelo texto da pagina do produto (ordem importa)
SITUACOES = [
    ("ESGOTADO", r"esgotad|sold[\s\-]*out|épuisé|epuise|complet\b|no longer available|indisponível|unavailable"),
    ("LEILAO", r"leilão|leilao|auction|enchère|enchere|place (a )?bid|fazer lance|dar lance"),
    ("SORTEIO", r"sorteio|prize draw|\bdraw\b|tirage au sort|participar do sorteio|enter the draw"),
    ("EM_BREVE", r"em breve|coming soon|bientôt|bientot|available from|disponível a partir|disponible à partir|opens on|abre em"),
    ("DISPONIVEL", r"adicionar ao carrinho|add to (cart|basket)|ajouter au panier|resgatar|redeem|réserver|book now"),
]
INTERESSANTES = {"DISPONIVEL", "LEILAO", "SORTEIO", "EM_BREVE"}

ESTADO_ARQ = "state.json"
FUSO_BR = timezone(timedelta(hours=-3))
HORA_RESUMO_DIARIO = 9  # horario de Brasilia
FALHAS_PARA_AVISAR = 3

TOKEN = os.environ.get("TELEGRAM_TOKEN", "").strip()
MODO = os.environ.get("MODO", "normal").strip().lower()


# ----------------------------------------------------------------------
# TELEGRAM
# ----------------------------------------------------------------------
def tg(metodo, dados=None):
    url = f"https://api.telegram.org/bot{TOKEN}/{metodo}"
    corpo = urllib.parse.urlencode(dados or {}).encode()
    with urllib.request.urlopen(url, data=corpo, timeout=30) as r:
        return json.loads(r.read().decode())


def descobrir_chat_id(estado):
    cid = os.environ.get("TELEGRAM_CHAT_ID", "").strip() or estado.get("chat_id")
    if cid:
        return cid
    resp = tg("getUpdates")
    for upd in reversed(resp.get("result", [])):
        msg = upd.get("message") or {}
        if msg.get("chat", {}).get("id"):
            cid = str(msg["chat"]["id"])
            estado["chat_id"] = cid
            return cid
    print("ERRO: nao encontrei o chat. Envie /start ao bot e rode de novo.")
    sys.exit(1)


def enviar(chat_id, texto, link=None, rotulo="🔗 Abrir experiência"):
    dados = {
        "chat_id": chat_id,
        "text": texto[:4000],
        "parse_mode": "HTML",
        "disable_web_page_preview": "true",
    }
    if link:
        dados["reply_markup"] = json.dumps({"inline_keyboard": [[{"text": rotulo, "url": link}]]})
    try:
        tg("sendMessage", dados)
    except Exception as e:  # nao derruba o monitor por falha de envio
        print("Falha ao enviar Telegram:", e)


def esc(t):
    return (t or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


# ----------------------------------------------------------------------
# COLETA
# ----------------------------------------------------------------------
def classificar(texto):
    for nome, padrao in SITUACOES:
        if re.search(padrao, texto, re.I):
            return nome
    return "INDEFINIDO"


def extrair_pontos(texto):
    m = re.search(r"(\d{1,3}(?:[.,\s]\d{3})+|\d{4,7})\s*(?:pontos|points|pts)", texto, re.I)
    return m.group(1) if m else None


def coletar_pais(navegador, cod, cfg, diag):
    ctx = navegador.new_context(locale=cfg["locale"], timezone_id=cfg["tz"],
                                extra_http_headers={"Accept-Language": cfg["locale"]})
    pagina = ctx.new_page()
    produtos = {}
    for url in PAGINAS:
        pagina.goto(url, wait_until="networkidle", timeout=60000)
        pagina.wait_for_timeout(2500)
        links = pagina.eval_on_selector_all(
            "a[href]", "els => els.map(e => [e.href, (e.innerText||'').trim()])")
        if diag is not None:
            diag.append(f"{cfg['bandeira']} {url}\n  título: {pagina.title()}\n  links: {len(links)}")
        for href, txt in links:
            if not href.startswith(BASE):
                continue
            if FILTRO_RG.search(href) or FILTRO_RG.search(txt):
                href = href.split("#")[0]
                if href.rstrip("/") in [p.rstrip("/") for p in PAGINAS]:
                    continue
                produtos.setdefault(href, txt.split("\n")[0][:120])

    resultado = {}
    for href, titulo in produtos.items():
        try:
            pagina.goto(href, wait_until="networkidle", timeout=60000)
            pagina.wait_for_timeout(1500)
            corpo = pagina.inner_text("body")
            h1 = pagina.locator("h1").first
            nome = (h1.inner_text().strip() if h1.count() else "") or titulo or href
            resultado[href] = {
                "nome": nome[:150],
                "situacao": classificar(corpo),
                "pontos": extrair_pontos(corpo),
            }
        except Exception as e:
            resultado[href] = {"nome": titulo or href, "situacao": "ERRO", "pontos": None}
            print("Erro em", href, e)
    ctx.close()
    return resultado


# ----------------------------------------------------------------------
# PRINCIPAL
# ----------------------------------------------------------------------
def carregar_estado():
    if os.path.exists(ESTADO_ARQ):
        with open(ESTADO_ARQ, encoding="utf-8") as f:
            return json.load(f)
    return {}


def salvar_estado(estado):
    with open(ESTADO_ARQ, "w", encoding="utf-8") as f:
        json.dump(estado, f, ensure_ascii=False, indent=1, sort_keys=True)


def main():
    if not TOKEN:
        print("ERRO: TELEGRAM_TOKEN nao configurado.")
        sys.exit(1)

    estado = carregar_estado()
    chat = descobrir_chat_id(estado)
    primeira_vez = "produtos" not in estado
    anteriores = estado.get("produtos", {})
    agora = datetime.now(FUSO_BR)
    diag = [] if MODO == "diagnostico" else None

    atuais = {}
    try:
        with sync_playwright() as p:
            nav = p.chromium.launch()
            for cod, cfg in PAISES.items():
                for href, info in coletar_pais(nav, cod, cfg, diag).items():
                    atuais.setdefault(href, {"nome": info["nome"], "pontos": info["pontos"], "paises": {}})
                    atuais[href]["paises"][cod] = info["situacao"]
                    if info["pontos"]:
                        atuais[href]["pontos"] = info["pontos"]
            nav.close()
        estado["falhas"] = 0
        estado["avisou_falha"] = False
    except Exception as e:
        estado["falhas"] = estado.get("falhas", 0) + 1
        print("Falha geral:", e)
        if estado["falhas"] >= FALHAS_PARA_AVISAR and not estado.get("avisou_falha"):
            enviar(chat, f"⚠️ <b>Robô Roland-Garros com problemas</b>\n"
                         f"{estado['falhas']} verificações seguidas falharam.\n<code>{esc(str(e))[:300]}</code>")
            estado["avisou_falha"] = True
        salvar_estado(estado)
        return

    # ---- modo diagnostico ----
    if diag is not None:
        linhas = ["🔎 <b>Diagnóstico do robô</b>", ""] + [esc(d) for d in diag]
        linhas.append(f"\nExperiências de Roland-Garros encontradas: {len(atuais)}")
        for href, info in list(atuais.items())[:25]:
            sit = " ".join(f"{PAISES[c]['bandeira']}{s}" for c, s in info["paises"].items())
            linhas.append(f"• {esc(info['nome'])} — {sit}")
        enviar(chat, "\n".join(linhas))

    # ---- comparacao e alertas ----
    if primeira_vez:
        enviar(chat, f"✅ <b>Robô Roland-Garros ativado!</b>\n"
                     f"Monitorando {len(atuais)} experiência(s) em "
                     f"{' '.join(c['bandeira'] for c in PAISES.values())}.\n"
                     f"Você será avisado quando surgir algo novo ou disponível.")
    else:
        for href, info in atuais.items():
            antes = anteriores.get(href, {}).get("paises", {})
            novo = href not in anteriores
            mudancas = [c for c, s in info["paises"].items()
                        if s in INTERESSANTES and antes.get(c) != s]
            if not novo and not mudancas:
                continue
            if novo and not any(s in INTERESSANTES for s in info["paises"].values()):
                titulo = "🆕 <b>Nova experiência publicada</b> (ainda sem resgate aberto)"
            elif any(info["paises"].get(c) == "DISPONIVEL" for c in mudancas) or \
                    (novo and "DISPONIVEL" in info["paises"].values()):
                titulo = "🚨🚨 <b>RESGATE DISPONÍVEL — ROLAND-GARROS</b> 🚨🚨"
            else:
                titulo = "🎾 <b>Novidade em Roland-Garros</b>"
            sit = "\n".join(f"{PAISES[c]['bandeira']} {s}" for c, s in info["paises"].items())
            pts = f"\n💰 {info['pontos']} pontos" if info.get("pontos") else ""
            enviar(chat, f"{titulo}\n\n🏟️ {esc(info['nome'])}{pts}\n\n{sit}\n\n"
                         f"⏰ {agora:%d/%m %H:%M}", link=href, rotulo="🔗 RESGATAR AGORA")

        # experiencias que sumiram do catalogo nao geram alerta; apenas saem do estado

    # ---- resumo diario (sinal de vida) ----
    hoje = agora.strftime("%Y-%m-%d")
    if agora.hour >= HORA_RESUMO_DIARIO and estado.get("ultimo_resumo") != hoje and not primeira_vez:
        disp = sum(1 for i in atuais.values() if any(s in INTERESSANTES for s in i["paises"].values()))
        enviar(chat, f"☀️ Robô Roland-Garros funcionando.\n"
                     f"{len(atuais)} experiência(s) monitoradas; {disp} com resgate/leilão/sorteio aberto ou anunciado.")
        estado["ultimo_resumo"] = hoje

    estado["produtos"] = atuais
    estado["ultima_verificacao"] = agora.isoformat(timespec="seconds")
    salvar_estado(estado)
    print(f"OK: {len(atuais)} experiencias verificadas.")


if __name__ == "__main__":
    main()
