
"""
Monitor ALL Accor Limitless Experiences - Roland-Garros (v3)
Alertas pelo Telegram quando surgem experiencias novas ou quando alguma
muda de situacao (ex.: esgotado -> disponivel).

Secrets: TELEGRAM_TOKEN (obrigatorio), TELEGRAM_CHAT_ID (opcional)
MODO=diagnostico -> relatorio + print + arquivo com todos os links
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

BASE = "https://limitlessexperiences.accor.com"
PAGINAS = [f"{BASE}/roland-garros", f"{BASE}/passion-sports"]

PAISES = {
    "BR": {"bandeira": "🇧🇷", "locale": "pt-BR", "tz": "America/Sao_Paulo"},
    "US": {"bandeira": "🇺🇸", "locale": "en-US", "tz": "America/New_York"},
    "FR": {"bandeira": "🇫🇷", "locale": "fr-FR", "tz": "Europe/Paris"},
    "GB": {"bandeira": "🇬🇧", "locale": "en-GB", "tz": "Europe/London"},
}

FILTRO_RG = re.compile(r"roland[\s\-_]*garros|philippe[\s\-]*chatrier|suzanne[\s\-]*lenglen", re.I)

SITUACOES = [
    ("ESGOTADO", r"esgotad|sold[\s\-]*out|épuisé|epuise|complet\b|no longer available|indisponível|unavailable|out of stock"),
    ("LEILAO", r"leilão|leilao|auction|enchère|enchere|place (a )?bid|fazer lance|dar lance"),
    ("SORTEIO", r"sorteio|prize draw|\bdraw\b|tirage au sort|enter the draw"),
    ("EM_BREVE", r"em breve|coming soon|bientôt|bientot|available from|disponível a partir|disponible à partir|opens on"),
    ("DISPONIVEL", r"adicionar ao carrinho|add to (cart|basket)|ajouter au panier|resgatar|redeem|réserver|book now"),
]
INTERESSANTES = {"DISPONIVEL", "LEILAO", "SORTEIO", "EM_BREVE"}

ESTADO_ARQ = "state.json"
FUSO_BR = timezone(timedelta(hours=-3))
HORA_RESUMO_DIARIO = 9
FALHAS_PARA_AVISAR = 3
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

TOKEN = os.environ.get("TELEGRAM_TOKEN", "").strip()
MODO = os.environ.get("MODO", "normal").strip().lower()

JS_LINKS = "els => els.map(e => [e.href, (e.innerText||'').trim()])"

JS_CARTOES = """() => {
  const out = [];
  const sel = '.product-item, li.item.product, [class*="product-item"], [class*="product-card"]';
  document.querySelectorAll(sel).forEach(c => {
    const a = c.querySelector('a[href]');
    if (a) out.push([a.href, (c.innerText || '').trim()]);
  });
  return out;
}"""

JS_SELETORES = """() => {
  const out = [];
  document.querySelectorAll('select').forEach(s => out.push('SELECT ' + (s.name||s.id) + ': ' +
     Array.from(s.options).map(o => o.value + '=' + o.text.trim()).join(' | ')));
  document.querySelectorAll('[class*="country"],[class*="store"],[class*="region"],[class*="language"],[class*="switcher"],[id*="switcher"]')
    .forEach(e => out.push('ELEM ' + e.tagName + '.' + e.className + ': ' + e.outerHTML.slice(0, 1500)));
  return out.slice(0, 60);
}"""


# ---------------- TELEGRAM ----------------
def tg(metodo, dados=None):
    url = f"https://api.telegram.org/bot{TOKEN}/{metodo}"
    with urllib.request.urlopen(url, data=urllib.parse.urlencode(dados or {}).encode(), timeout=30) as r:
        return json.loads(r.read().decode())


def descobrir_chat_id(estado):
    cid = os.environ.get("TELEGRAM_CHAT_ID", "").strip() or estado.get("chat_id")
    if cid:
        return cid
    for upd in reversed(tg("getUpdates").get("result", [])):
        msg = upd.get("message") or {}
        if msg.get("chat", {}).get("id"):
            estado["chat_id"] = str(msg["chat"]["id"])
            return estado["chat_id"]
    print("ERRO: nao encontrei o chat. Envie /start ao bot e rode de novo.")
    sys.exit(1)


def enviar(chat_id, texto, link=None, rotulo="🔗 Abrir experiência"):
    dados = {"chat_id": chat_id, "text": texto[:4000], "parse_mode": "HTML",
             "disable_web_page_preview": "true"}
    if link:
        dados["reply_markup"] = json.dumps({"inline_keyboard": [[{"text": rotulo, "url": link}]]})
    try:
        tg("sendMessage", dados)
    except Exception as e:
        print("Falha ao enviar Telegram:", e)


def enviar_arquivo(chat_id, conteudo, legenda="", metodo="sendPhoto", campo="photo",
                   nome="p.png", tipo="image/png"):
    lim = "----robo" + str(int(time.time()))
    partes = [f"--{lim}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n".encode()
              for k, v in (("chat_id", chat_id), ("caption", legenda))]
    partes.append(f"--{lim}\r\nContent-Disposition: form-data; name=\"{campo}\"; filename=\"{nome}\"\r\n"
                  f"Content-Type: {tipo}\r\n\r\n".encode() + conteudo + b"\r\n")
    partes.append(f"--{lim}--\r\n".encode())
    req = urllib.request.Request(f"https://api.telegram.org/bot{TOKEN}/{metodo}", data=b"".join(partes),
                                 headers={"Content-Type": f"multipart/form-data; boundary={lim}"})
    try:
        urllib.request.urlopen(req, timeout=60)
    except Exception as e:
        print("Falha ao enviar arquivo:", e)


def esc(t):
    return (t or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


# ---------------- COLETA ----------------
def classificar(texto):
    for nome, padrao in SITUACOES:
        if re.search(padrao, texto, re.I):
            return nome
    return "INDEFINIDO"


def extrair_pontos(texto):
    m = re.search(r"(\d{1,3}(?:[.,\s]\d{3})+|\d{4,7})\s*(?:pontos|points|pts)", texto, re.I)
    return m.group(1) if m else None


def abrir(pagina, url):
    resp = pagina.goto(url, wait_until="domcontentloaded", timeout=60000)
    try:
        pagina.wait_for_load_state("networkidle", timeout=20000)
    except Exception:
        pass
    pagina.wait_for_timeout(4000)
    return resp


def coletar_pais(nav, cfg, diag, total_links, fotos, dump=None):
    ctx = nav.new_context(locale=cfg["locale"], timezone_id=cfg["tz"], user_agent=UA,
                          viewport={"width": 1366, "height": 900},
                          extra_http_headers={"Accept-Language": cfg["locale"]})
    pagina = ctx.new_page()
    produtos = {}
    paginas_norm = [p.rstrip("/") for p in PAGINAS]
    for url in PAGINAS:
        resp = abrir(pagina, url)
        links = pagina.eval_on_selector_all("a[href]", JS_LINKS)
        cartoes = pagina.evaluate(JS_CARTOES)
        pagina_rg = "roland-garros" in url
        total_links.append(len(links))
        if diag is not None:
            diag.append(f"{cfg['bandeira']} {url}\n  HTTP: {resp.status if resp else '?'} | "
                        f"links: {len(links)} | cartões de produto: {len(cartoes)}")
            if not fotos:
                fotos.append(pagina.screenshot(full_page=True))
        if dump is not None:
            dump.append(f"\n===== {url} =====\nCARTOES ({len(cartoes)}):")
            dump.extend(f"  {h} || {t[:150]}".replace("\n", " / ") for h, t in cartoes)
            dump.append(f"LINKS ({len(links)}):")
            dump.extend(f"  {h} || {t[:80]}".replace("\n", " / ") for h, t in links)
            if pagina_rg:
                dump.append("SELETORES DE PAIS/IDIOMA:")
                dump.extend("  " + x for x in pagina.evaluate(JS_SELETORES))

        candidatos = [(h, t, True) for h, t in cartoes] + [(h, t, False) for h, t in links]
        for href, txt, eh_cartao in candidatos:
            if not href.startswith(BASE):
                continue
            if (eh_cartao and pagina_rg) or FILTRO_RG.search(href) or FILTRO_RG.search(txt):
                href = href.split("#")[0].split("?")[0]
                if href.rstrip("/") not in paginas_norm:
                    produtos.setdefault(href, txt.split("\n")[0][:120])

    resultado = {}
    for href, titulo in produtos.items():
        try:
            abrir(pagina, href)
            corpo = pagina.inner_text("body")
            h1 = pagina.locator("h1").first
            nome = (h1.inner_text().strip() if h1.count() else "") or titulo or href
            resultado[href] = {"nome": nome[:150], "situacao": classificar(corpo),
                               "pontos": extrair_pontos(corpo)}
        except Exception as e:
            resultado[href] = {"nome": titulo or href, "situacao": "ERRO", "pontos": None}
            print("Erro em", href, e)
    ctx.close()
    return resultado


# ---------------- PRINCIPAL ----------------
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
    primeira_vez = not estado.get("produtos")
    anteriores = estado.get("produtos", {})
    agora = datetime.now(FUSO_BR)
    diag = [] if MODO == "diagnostico" else None
    dump = [] if MODO == "diagnostico" else None

    atuais = {}
    try:
        with sync_playwright() as p:
            nav = p.chromium.launch(args=["--disable-blink-features=AutomationControlled"])
            total_links, fotos = [], []
            for cod, cfg in PAISES.items():
                d = dump if cod == "BR" else None
                for href, info in coletar_pais(nav, cfg, diag, total_links, fotos, d).items():
                    item = atuais.setdefault(href, {"nome": info["nome"], "pontos": None, "paises": {}})
                    item["paises"][cod] = info["situacao"]
                    item["pontos"] = info["pontos"] or item["pontos"]
            nav.close()

        if diag is not None:
            if fotos:
                enviar_arquivo(chat, fotos[0], "Print da página Roland-Garros", "sendDocument",
                               "document", "pagina.png", "image/png")
            if dump:
                enviar_arquivo(chat, "\n".join(dump).encode("utf-8"), "Lista completa de links",
                               "sendDocument", "document", "diagnostico.txt", "text/plain")
            linhas = ["🔎 <b>Diagnóstico do robô (v3)</b>", ""] + [esc(x) for x in diag]
            linhas.append(f"\nExperiências de Roland-Garros encontradas: {len(atuais)}")
            for info in list(atuais.values())[:25]:
                sit = " ".join(f"{PAISES[c]['bandeira']}{s}" for c, s in info["paises"].items())
                linhas.append(f"• {esc(info['nome'])} — {sit}")
            enviar(chat, "\n".join(linhas))

        if sum(total_links) == 0:
            raise RuntimeError("as páginas carregaram vazias (manutenção ou bloqueio do site)")
        estado["falhas"] = 0
        estado["avisou_falha"] = False
    except Exception as e:
        estado["falhas"] = estado.get("falhas", 0) + 1
        print("Falha:", e)
        if estado["falhas"] >= FALHAS_PARA_AVISAR and not estado.get("avisou_falha"):
            enviar(chat, f"⚠️ <b>Robô Roland-Garros com problemas</b>\n"
                         f"{estado['falhas']} verificações seguidas falharam.\n<code>{esc(str(e))[:300]}</code>")
            estado["avisou_falha"] = True
        salvar_estado(estado)
        return

    if primeira_vez:
        if atuais:
            enviar(chat, f"✅ <b>Robô Roland-Garros ativo</b>\nLinha de base registrada: "
                         f"{len(atuais)} experiência(s). A partir de agora aviso qualquer novidade.")
    else:
        for href, info in atuais.items():
            antes = anteriores.get(href, {}).get("paises", {})
            novo = href not in anteriores
            mudancas = [c for c, s in info["paises"].items() if s in INTERESSANTES and antes.get(c) != s]
            if not novo and not mudancas:
                continue
            if "DISPONIVEL" in [info["paises"].get(c) for c in mudancas] or \
                    (novo and "DISPONIVEL" in info["paises"].values()):
                titulo = "🚨🚨 <b>RESGATE DISPONÍVEL — ROLAND-GARROS</b> 🚨🚨"
            elif novo and not mudancas:
                titulo = "🆕 <b>Nova experiência publicada</b> (ainda sem resgate aberto)"
            else:
                titulo = "🎾 <b>Novidade em Roland-Garros</b>"
            sit = "\n".join(f"{PAISES[c]['bandeira']} {s}" for c, s in info["paises"].items())
            pts = f"\n💰 {info['pontos']} pontos" if info.get("pontos") else ""
            enviar(chat, f"{titulo}\n\n🏟️ {esc(info['nome'])}{pts}\n\n{sit}\n\n⏰ {agora:%d/%m %H:%M}",
                   link=href, rotulo="🔗 RESGATAR AGORA")

    hoje = agora.strftime("%Y-%m-%d")
    if agora.hour >= HORA_RESUMO_DIARIO and estado.get("ultimo_resumo") != hoje and not primeira_vez:
        disp = sum(1 for i in atuais.values() if any(s in INTERESSANTES for s in i["paises"].values()))
        enviar(chat, f"☀️ Robô Roland-Garros funcionando.\n{len(atuais)} experiência(s) monitoradas; "
                     f"{disp} com resgate/leilão/sorteio aberto ou anunciado.")
        estado["ultimo_resumo"] = hoje

    if atuais:
        estado["produtos"] = atuais
    estado["ultima_verificacao"] = agora.isoformat(timespec="seconds")
    salvar_estado(estado)
    print(f"OK: {len(atuais)} experiencias verificadas.")


if __name__ == "__main__":
    main()
