#!/usr/bin/env python3
"""Gera a primeira página do jornal do dia em docs/index.html (só biblioteca padrão)."""
import datetime, html, json, os, re, sys, time, unicodedata
import urllib.error, urllib.parse, urllib.request
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from zoneinfo import ZoneInfo

RAIZ = os.path.dirname(os.path.abspath(__file__))
CFG = json.load(open(os.path.join(RAIZ, "fontes.json"), encoding="utf-8"))
OPC = CFG["configuracoes"]
MODELOS = [m for m in [os.environ.get("GEMINI_MODEL"), "gemini-flash-lite-latest", "gemini-3.5-flash-lite",
                       "gemini-3.8-flash", "gemini-3.6-flash"] if m]
UA = {"User-Agent": "Mozilla/5.0 (compatible; JornalDiario/1.0)"}
DIAS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
MESES = ["January", "February", "March", "April", "May", "June", "July", "August",
         "September", "October", "November", "December"]


def baixar(url, limite=None, t=25):
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=t) as r:
        return r.read(limite)


def ln(tag):
    return tag.rsplit("}", 1)[-1]


def limpar(txt, n=500):
    txt = re.sub(r"<[^>]+>", " ", html.unescape(txt or ""))
    return re.sub(r"\s+", " ", html.unescape(txt)).strip()[:n]


def data(txt):
    for f in (parsedate_to_datetime, lambda s: datetime.datetime.fromisoformat(s.replace("Z", "+00:00"))):
        try:
            d = f(txt.strip())
            return d if d.tzinfo else d.replace(tzinfo=datetime.timezone.utc)
        except Exception:
            pass
    return None


def imagem_do_item(el, blob):
    for c in el.iter():
        n, u = ln(c.tag), c.get("url") or ""
        tipo = (c.get("type") or "") + (c.get("medium") or "")
        if u and n in ("content", "thumbnail", "enclosure") and (
                n == "thumbnail" or "image" in tipo or re.search(r"\.(jpe?g|png|webp)", u, re.I)):
            return u
    m = re.search(r'<img[^>]+src=["\']([^"\']+)', blob)
    return html.unescape(m.group(1)) if m else ""


def ler_feed(fonte, url=None):
    bruto = baixar(url or fonte["url"])
    try:
        raiz = ET.fromstring(bruto)
    except ET.ParseError:
        # alguns feeds vêm com XML levemente inválido (caracteres de controle,
        # atributos sem espaço entre si, & solto); limpa e tenta de novo
        limpo = re.sub(rb"[\x00-\x08\x0b\x0c\x0e-\x1f]", b" ", bruto)
        limpo = re.sub(rb'"(xmlns[:=])', rb'" \1', limpo)
        limpo = re.sub(rb"&(?!(?:amp|lt|gt|quot|apos|#\d+|#x[0-9a-fA-F]+);)", b"&amp;", limpo)
        raiz = ET.fromstring(limpo)
    limite = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=fonte.get("horas", OPC["horas_recentes"]))
    itens = []
    for el in raiz.iter():
        if ln(el.tag) not in ("item", "entry"):
            continue
        d = {}
        for c in el:
            d.setdefault(ln(c.tag), c)
        txt = lambda k: (d[k].text or "") if k in d else ""
        link = (d["link"].get("href") or d["link"].text or "").strip() if "link" in d else ""
        blob = txt("encoded") + (txt("description") or next((c.text for c in el.iter() if ln(c.tag) == "description" and c.text), "")) + txt("summary") + txt("content")
        quando = next((data(txt(k)) for k in ("pubDate", "published", "updated", "date") if txt(k)), None)
        if not link or (quando and quando < limite):
            continue
        itens.append({"fonte": fonte["nome"], "titulo": limpar(txt("title"), 200), "link": link,
                      "resumo": limpar(blob, 400), "texto": limpar(blob, 1600), "video": bool(fonte.get("youtube")), "ia": bool(fonte.get("ia")), "imagem": imagem_do_item(el, blob), "quando": quando, "hint": fonte.get("secao", "")})
    itens.sort(key=lambda i: i["quando"] or datetime.datetime.min.replace(tzinfo=datetime.timezone.utc), reverse=True)
    lim = fonte.get("max", OPC["itens_por_fonte"])
    for n, it in enumerate(itens):
        it["extra"] = n >= lim
        it["pos_fonte"] = n
    return itens[:lim * OPC.get("fator_extra", 2)]


def ler_youtube(fonte):
    canal = fonte.get("canal_id")
    if not canal:
        h = baixar(f"https://www.youtube.com/{fonte['youtube']}", 2000000).decode("utf-8", "replace")
        m = re.search(r"channel_id=(UC[\w-]{22})", h) or re.search(r'"(?:channelId|externalId)":"(UC[\w-]{22})"', h)
        if not m:
            raise ValueError('não achei o canal; coloque "canal_id" no fontes.json')
        canal = m.group(1)
    return ler_feed(fonte, f"https://www.youtube.com/feeds/videos.xml?channel_id={canal}")


def ler_pagina(fonte):
    """Plano B: lê as manchetes direto da página quando o RSS falha."""
    base = fonte["plano_b"]
    h = baixar(base, 1500000).decode("utf-8", "replace")
    itens, vistos = [], set()
    for href, txt in re.findall(r'<a[^>]+href="([^"#]+)"[^>]*>(.*?)</a>', h, re.S):
        titulo, link = limpar(txt, 200), urllib.parse.urljoin(base, href)
        if len(titulo) < 30 or link in vistos or urllib.parse.urlparse(link).netloc != urllib.parse.urlparse(base).netloc:
            continue
        vistos.add(link)
        itens.append({"fonte": fonte["nome"], "titulo": titulo, "link": link, "resumo": "", "texto": "", "imagem": "", "quando": None, "hint": fonte.get("secao", ""), "pos_fonte": len(itens)})
    return itens[:fonte.get("max", OPC["itens_por_fonte"])]


def og_image(link):
    if "news.google.com" in link:
        return ""
    try:
        h = baixar(link, 250000, 10).decode("utf-8", "replace")
    except Exception:
        return ""
    for p in (r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)',
              r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:image["\']'):
        m = re.search(p, h)
        if m:
            return html.unescape(m.group(1))
    return ""


SECOES_VALIDAS = "Brazil, Politics, World, Economy, Sports, Technology, Science, Space, Koreas, Cinema, Video, Health, Culture, Other"


def prompt(itens, n, capa):
    orient = OPC.get("orientacao_editorial", "")
    linhas = "\n".join(
        f'[{i["id"]}] ({i["fonte"]}{", VIDEO" if i.get("video") else ""}) {i["titulo"]} :: {i["resumo"][:220]}'
        for i in itens)
    minimos = OPC.get("minimo_por_secao", {})
    cotas = ", ".join(f"{s} at least {q}" for s, q in minimos.items())
    return f"""You are the editor-in-chief of a daily English-language newspaper. Below are {len(itens)} items collected from several sources (some originally in Portuguese).
Pick up to {n} items worth publishing, in strict order of importance. The first {capa} form the front page; the rest fill the section tabs, so they must still be relevant but can be less important.
The FIRST item must be the main headline of the day: the single most consequential story, preferably the event several major sources lead with. Do not lead with a niche or curiosity story when a major event exists.
Section quotas (counting each story in its section; a Brazil-related story also counts for Brazil): {cotas}. Within Technology, at least half of the stories must be about artificial intelligence (AI models, AI companies, AI research, AI products and AI policy), because that is where the market is; prefer AI stories when choosing Technology items. Culture and Video have no minimum. The Cinema section covers film releases in theaters and on streaming services, plus the movie business; put movie and streaming-release stories there, not in Culture. Treat every section equally and put each section's leading stories as high as possible, so they top their own tab instead of being buried.
The front page (the first {capa} items) must be MIXED across sections, in order of importance: never group the front page by section and never let one section dominate it (at most 5 stories from any single section among the first {capa}). No section gets special treatment on the front page.
Remove duplicates (the same event from different sources: keep only one), cut noise, sensationalism and trivia, and balance the topics without letting any single source dominate.
Publisher's guidance for the front page: {orient}
Write EVERYTHING in English (translate Portuguese items), staying faithful to the original and without inventing facts. Items marked VIDEO are YouTube videos: use the Video section and say what the video is about.
HEADLINE RULE (impartial rewrite): rewrite every headline in your own neutral words. No loaded adjectives, no accusatory verbs, no partisan framing, no clickbait and no withheld information. State only the fact: who did what, where and when. When a story is someone's claim, attribute it ("X says", "according to Y", "opposition criticises") instead of presenting opinion as fact. Keep names and numbers exact.
For each chosen item return: id (the number in brackets), titulo (impartial headline, up to 90 characters), resumo (4 sentences for the first item, 2 sentences for items 2 to {capa}, 1 sentence for the rest), secao (exactly one of: {SECOES_VALIDAS}), brasil (true only if the story is about Brazil and is not sports, whatever its section; otherwise false).
Reply ONLY with JSON: {{"itens":[{{"id":0,"titulo":"...","resumo":"...","secao":"...","brasil":false}}]}}

ITEMS:
{linhas}"""


def gemini(texto):
    corpo = json.dumps({"contents": [{"parts": [{"text": texto}]}],
                        "generationConfig": {"responseMimeType": "application/json",
                                             "temperature": 0.3}}).encode()
    for modelo in MODELOS:
        req = urllib.request.Request(
            f"https://generativelanguage.googleapis.com/v1beta/models/{modelo}:generateContent",
            data=corpo,
            headers={"Content-Type": "application/json",
                     "x-goog-api-key": os.environ["GEMINI_API_KEY"].strip()})
        for tentativa in range(3):
            try:
                with urllib.request.urlopen(req, timeout=120) as r:
                    saida = json.load(r)["candidates"][0]["content"]["parts"][0]["text"]
                itens = json.loads(re.sub(r"^```(?:json)?|```$", "", saida.strip()).strip())["itens"]
                print(f"Modelo usado: {modelo}")
                return itens
            except urllib.error.HTTPError as e:
                print(f"[aviso] {modelo}: HTTP {e.code}")
                if e.code in (500, 503) and tentativa < 2:
                    time.sleep(20 * (tentativa + 1))
                    continue
                break
            except (ValueError, KeyError, IndexError):
                print(f"[aviso] {modelo}: resposta inválida")
                break
    raise RuntimeError("Nenhum modelo do Gemini respondeu; veja os avisos acima.")


def prompt_detalhe(itens):
    linhas = "\n".join(f'[{i["id"]}] ({i["fonte"]}) {i["titulo"]} :: {i.get("texto") or i["resumo"]}' for i in itens)
    return f"""You are a newspaper editor. For each story below, write "detalhe": a clear reading-page text of 90 to 140 words in English, as 2 short paragraphs separated by a blank line.
Use ONLY facts that appear in the provided text (translate Portuguese). Do not repeat the headline word for word. If the text is short, write fewer words instead of inventing anything. For videos, say what the video covers.
Reply ONLY with JSON: {{"itens":[{{"id":0,"detalhe":"..."}}]}}

STORIES:
{linhas}"""


PT = re.compile(r"[ãõçáéíóúâêôà]| (de|do|da|dos|das|em|para|com|que|uma|não|após|sobre|pelo|pela) ", re.I)


def prompt_editorial(itens):
    linhas = "\n".join(f'[{i["id"]}] ({i["fonte"]}) {i["titulo"]} :: {i.get("detalhe") or i.get("texto") or i["resumo"]}' for i in itens)
    return f"""You are the opinion editor of a daily English-language newspaper. For each story below, write "editorial": an analysis piece of 160 to 230 words in English, as 3 short paragraphs separated by a blank line.
Paragraph 1: the context. Paragraph 2: why it matters and who is affected. Paragraph 3: what to watch next.
Use ONLY facts that appear in the provided text; never invent numbers, quotes or events. Where you go beyond the facts, make it clear it is analysis ("This suggests...", "One risk is..."). Keep a confident, sober editorial voice; no insults, no slogans.
Reply ONLY with JSON: {{"itens":[{{"id":0,"editorial":"..."}}]}}

STORIES:
{linhas}"""


def complementar(itens, obrig_ids, lote=30):
    """Traduz títulos para inglês; obrigatórios recebem também resumo e seção. Repete o que falhou."""
    res, pend = {}, list(itens)
    for rodada in range(3):
        for k in range(0, len(pend), lote):
            linhas = "\n".join(
                f'[{i["id"]}] ({i["fonte"]}{", MUST" if i["id"] in obrig_ids else ""}) {i["titulo"]}'
                + (f' :: {i["resumo"][:200]}' if i["id"] in obrig_ids else "") for i in pend[k:k + lote])
            pedido = f"""You are a newspaper editor. Below are news items, one per line.
For every item whose headline is NOT already in English, return its id and "titulo": the headline translated to English (up to 90 characters, faithful, nothing invented).
Items marked MUST are different: ALWAYS return them, with "titulo" (English, up to 90 characters, rewritten impartially in your own neutral words: no loaded adjectives, no accusatory verbs, no partisan framing, no clickbait; attribute claims to whoever made them), "resumo" (1 or 2 faithful sentences in English), "secao" (exactly one of: {SECOES_VALIDAS}) and "brasil" (true only if the story is about Brazil and is not sports; otherwise false).
Do not return English-language items that are not marked MUST.
Reply ONLY with JSON: {{"itens":[{{"id":0,"titulo":"...","resumo":"...","secao":"...","brasil":false}}]}}

ITEMS:
{linhas}"""
            try:
                for e in gemini(pedido):
                    try:
                        res[int(re.sub(r"\D", "", str(e.get("id"))))] = e
                    except ValueError:
                        pass
            except Exception as ex:
                print(f"[aviso] complemento rodada {rodada + 1} lote {k // lote + 1} falhou: {ex}")
        pend = [i for i in pend if i["id"] not in res and (i["id"] in obrig_ids or PT.search(i["titulo"]))]
        if not pend:
            break
    return res


def video_id(it):
    m = re.search(r"(?:[?&]v=|youtu\.be/|/shorts/)([\w-]{11})", it.get("link", "")) if it.get("video") else None
    return m.group(1) if m else ""


ORDEM = ["Brazil", "Politics", "World", "Economy", "Sports", "Technology", "Science", "Space", "Koreas",
         "Cinema", "Video", "Health", "Culture", "Other"]
ALIAS = {"brasil": "Brazil", "politica": "Politics", "mundo": "World", "economia": "Economy", "esporte": "Sports",
         "tecnologia": "Technology", "ciencia": "Science", "espaco": "Space", "coreias": "Koreas",
         "saude": "Health", "cultura": "Culture", "cinema": "Cinema", "movies": "Cinema", "outros": "Other", "tech": "Technology", "sport": "Sports"}
SECOES = {"politics": "#1D4ED8", "world": "#0F766E", "economy": "#15803D", "sports": "#C2410C",
          "technology": "#6D28D9", "health": "#BE185D", "brazil": "#A16207", "culture": "#7E22CE",
          "science": "#0E7490", "space": "#3730A3", "koreas": "#A21CAF", "video": "#B91C1C", "cinema": "#9D174D"}
SANS = '"Inter",system-ui,-apple-system,"Segoe UI",sans-serif'
DARK = ("--fundo:#0B1220;--cartao:#121B2E;--tinta:#E8EDF6;--suave:#9AA7BC;--linha:#233049;--marca:#070D1A;"
        "--marca2:#0E2347;--sombra:0 1px 2px rgba(0,0,0,.35);--alta:0 12px 30px rgba(0,0,0,.5);color-scheme:dark")

CSS = """
:root{--fundo:#F4F6FA;--cartao:#fff;--tinta:#0F172A;--suave:#5B6678;--linha:#E3E8F0;--marca:#0B1F3A;--marca2:#14325F;--alerta:#D7263D;
--sombra:0 1px 2px rgba(15,23,42,.05),0 4px 14px rgba(15,23,42,.06);--alta:0 2px 4px rgba(15,23,42,.06),0 14px 32px rgba(15,23,42,.16);color-scheme:light}
:root[data-theme="dark"]{@@DARK@@}
@media(prefers-color-scheme:dark){:root:not([data-theme="light"]){@@DARK@@}}
*{box-sizing:border-box}
html{scroll-behavior:smooth}
body{margin:0;background:var(--fundo);color:var(--tinta);font:18px/1.65 "Source Serif 4",Georgia,serif;-webkit-font-smoothing:antialiased}
a{color:inherit;text-decoration:none}
a:focus-visible,button:focus-visible{outline:3px solid var(--alerta);outline-offset:2px}
.topo{background:linear-gradient(135deg,var(--marca),var(--marca2));color:#fff;border-bottom:4px solid var(--alerta)}
.faixa{max-width:1480px;margin:0 auto;padding:26px clamp(18px,3vw,44px);display:flex;flex-wrap:wrap;gap:14px 24px;align-items:center;justify-content:space-between}
h1{font:800 clamp(1.9rem,5vw,3rem)/1 SANS;letter-spacing:-.03em;margin:0}
.data{display:block;margin-top:8px;color:#B9C4D6;font:500 .95rem SANS}
.metas{display:flex;flex-wrap:wrap;align-items:center;gap:8px;font:600 .85rem SANS}
.pilula{background:rgba(255,255,255,.12);padding:6px 12px;border-radius:99px}
.tema{width:36px;height:36px;border-radius:50%;border:1px solid rgba(255,255,255,.28);background:transparent;color:#fff;font-size:1.05rem;cursor:pointer}
.tema:hover{background:rgba(255,255,255,.14)}
.abas{position:sticky;top:0;z-index:20;background:var(--fundo);border-bottom:1px solid var(--linha)}
@supports(backdrop-filter:blur(8px)){.abas{background:color-mix(in srgb,var(--fundo) 86%,transparent);backdrop-filter:blur(10px)}}
.abas-in{position:relative;max-width:1480px;margin:0 auto;display:flex;gap:8px;overflow-x:auto;padding:10px clamp(18px,3vw,44px);scrollbar-width:none}
.abas-in::-webkit-scrollbar{display:none}
.aba{flex:none;display:inline-flex;align-items:center;gap:8px;border:1px solid var(--linha);background:var(--cartao);color:var(--tinta);font:600 .9rem SANS;padding:8px 14px;border-radius:99px;cursor:pointer;transition:background .15s,border-color .15s,color .15s}
.aba:hover{border-color:var(--cor)}
.aba[aria-selected="true"]{background:var(--cor);border-color:var(--cor);color:#fff}
.ponto{width:8px;height:8px;border-radius:50%;background:var(--cor)}
.aba[aria-selected="true"] .ponto{background:#fff}
.n{font-size:.8rem;font-weight:700;opacity:.6}
.no-js .abas{display:none}
main{max-width:1480px;margin:0 auto;padding:36px clamp(18px,3vw,44px) 60px}
.painel{animation:entra .25s ease}
@keyframes entra{from{opacity:0;transform:translateY(8px)}to{opacity:1;transform:none}}
.destaque{display:grid;grid-template-columns:1.8fr 1fr;gap:30px;margin-bottom:60px}
.hero{position:relative;min-height:600px;border-radius:18px;overflow:hidden;color:#fff;display:flex;align-items:flex-end;background:linear-gradient(135deg,var(--cor),#0B1F3A);box-shadow:var(--alta)}
.hero img{position:absolute;inset:0;width:100%;height:100%;object-fit:cover}
.hero::after{content:"";position:absolute;inset:0;background:linear-gradient(to top,rgba(6,12,24,.93) 0%,rgba(6,12,24,.55) 45%,rgba(6,12,24,0) 78%)}
.hero .corpo{position:relative;z-index:1;padding:42px;width:100%}
.hero h2{font:800 clamp(1.9rem,3.8vw,3.3rem)/1.08 SANS;letter-spacing:-.02em;margin:.55rem 0}
.hero h2 a:hover{text-decoration:underline}
.hero p{font-size:1.22rem;color:#E3E9F3;margin:0 0 .9rem;max-width:68ch}
.hero .rodape{color:#C9D3E3}
.lateral{display:grid;gap:22px;align-content:start}
.card,.mini{position:relative;background:var(--cartao);border:1px solid var(--linha);border-top:3px solid var(--cor);border-radius:14px;overflow:hidden;box-shadow:var(--sombra);transition:transform .18s,box-shadow .18s}
.card:hover,.mini:hover{transform:translateY(-3px);box-shadow:var(--alta)}
.card img{width:100%;aspect-ratio:16/10;object-fit:cover;display:block;background:var(--linha);transition:transform .5s}
.card:hover img{transform:scale(1.04)}
.corpo{padding:22px 24px 24px}
.mini{display:grid;grid-template-columns:150px 1fr;border-top-width:1px;border-left:4px solid var(--cor)}
.mini.sem{grid-template-columns:1fr}
.mini img{width:100%;height:100%;object-fit:cover;background:var(--linha)}
.chip{display:inline-block;background:var(--cor);color:#fff;font:700 .75rem/1 SANS;padding:5px 10px;border-radius:99px}
h3{font:700 1.22rem/1.3 SANS;letter-spacing:-.01em;margin:.6rem 0 .4rem}
.mini h3{font-size:1.1rem}
.card p,.mini p{margin:0 0 .85rem;color:var(--suave);font-size:1.04rem;display:-webkit-box;-webkit-line-clamp:4;-webkit-box-orient:vertical;overflow:hidden}
.mini p{-webkit-line-clamp:2}
.rodape{display:flex;justify-content:space-between;gap:12px;font:600 .8rem SANS;color:var(--suave)}
.card h3 a::after,.mini h3 a::after{content:"";position:absolute;inset:0}
.card.grande{grid-column:span 2;display:grid;grid-template-columns:1.25fr 1fr}
.card.grande img{height:100%;min-height:330px;aspect-ratio:auto}
.card.grande .corpo{align-self:center;padding:34px}
.card.grande h3{font-size:2rem;line-height:1.2}
.card.grande p{-webkit-line-clamp:6;font-size:1.12rem}
.secao{font:800 1.6rem SANS;margin:0 0 26px;padding-left:12px;border-left:5px solid var(--alerta)}
.cab-secao{display:flex;align-items:baseline;gap:14px;margin-bottom:30px;padding-left:14px;border-left:6px solid var(--cor)}
.cab-secao h2{font:800 2.3rem/1.1 SANS;margin:0;letter-spacing:-.02em}
.cab-secao span{color:var(--suave);font:600 .9rem SANS}
.grade{display:grid;grid-template-columns:repeat(auto-fill,minmax(310px,1fr));gap:30px}
footer{max-width:1480px;margin:0 auto;padding:0 clamp(18px,3vw,44px) 40px;color:var(--suave);font:500 .85rem SANS}
@media(max-width:900px){.destaque{grid-template-columns:1fr}.hero{min-height:390px}}
@media(max-width:820px){.card.grande{grid-column:auto;display:block}.card.grande img{aspect-ratio:16/10;min-height:0}}
@media(max-width:520px){.mini{grid-template-columns:96px 1fr}.hero .corpo{padding:20px}.faixa{padding:18px 20px}}
@media(prefers-reduced-motion:reduce){html{scroll-behavior:auto}.painel{animation:none}*{transition:none!important}}
@media print{.topo{background:#fff;color:#000}.data{color:#444}.abas,.tema{display:none}.painel[hidden]{display:block!important}.card,.mini,.hero{break-inside:avoid;box-shadow:none}}
article[data-i]{cursor:pointer}
body.l-aberto{overflow:hidden}
.leitor{position:fixed;inset:0;z-index:50;display:flex;justify-content:center;align-items:flex-start;overflow-y:auto;padding:clamp(0px,3vw,36px)}
.leitor[hidden]{display:none}
.l-fundo{position:fixed;inset:0;background:rgba(6,12,24,.64);backdrop-filter:blur(3px)}
.l-caixa{position:relative;width:min(1180px,100%);min-height:60vh;background:var(--fundo);border-radius:20px;box-shadow:var(--alta);border-top:6px solid var(--cor,#D7263D);animation:entra .22s ease}
.l-barra{position:sticky;top:0;z-index:2;display:flex;align-items:center;justify-content:space-between;gap:12px;padding:14px clamp(18px,3vw,36px);background:var(--fundo);border-bottom:1px solid var(--linha);border-radius:14px 14px 0 0}
.l-acoes{display:flex;align-items:center;gap:10px}
.btn{font:700 .85rem SANS;background:var(--tinta);color:var(--fundo);padding:10px 18px;border-radius:99px}
.btn:hover{opacity:.88}
#l-x{width:40px;height:40px;border-radius:50%;border:1px solid var(--linha);background:var(--cartao);color:var(--tinta);font-size:1.05rem;cursor:pointer}
#l-x:hover{border-color:var(--cor)}
.l-grade{display:grid;grid-template-columns:minmax(0,1fr) 330px;gap:clamp(24px,4vw,56px);padding:clamp(20px,3.5vw,46px)}
.l-main h2{font:800 clamp(1.9rem,4vw,3.1rem)/1.1 SANS;letter-spacing:-.025em;margin:.8rem 0 .9rem}
.l-deck{font:italic 400 clamp(1.15rem,2vw,1.4rem)/1.5 "Source Serif 4",Georgia,serif;color:var(--suave);margin:0 0 1.2rem}
.l-meta{display:flex;flex-wrap:wrap;gap:14px;font:600 .85rem SANS;color:var(--suave);padding-bottom:18px;border-bottom:1px solid var(--linha);margin-bottom:24px}
.l-midia{margin:0 0 28px}
.l-midia img,.l-midia iframe{width:100%;aspect-ratio:16/9;object-fit:cover;border:0;border-radius:14px;display:block;background:var(--linha)}
.l-texto p{font-size:1.22rem;line-height:1.75;margin:0 0 1.2rem;max-width:68ch}
.l-aviso{font:500 .82rem/1.5 SANS;color:var(--suave);border-top:1px solid var(--linha);padding-top:14px;margin:28px 0 0}
.l-mais{align-self:start;position:sticky;top:84px;background:var(--cartao);border:1px solid var(--linha);border-radius:14px;padding:18px 20px}
.l-mais h3{font:800 1rem SANS;margin:0 0 6px}
.l-mais button{display:block;width:100%;text-align:left;background:none;border:0;border-top:1px solid var(--linha);padding:13px 0;color:var(--tinta);font:600 .96rem/1.35 SANS;cursor:pointer}
#l-lista button:first-child{border-top:0}
.l-mais button:hover{color:var(--cor)}
.l-mais small{display:block;color:var(--suave);font:500 .75rem SANS;margin-top:4px}
@media(max-width:900px){.l-grade{grid-template-columns:1fr}.l-mais{position:static}}
@media(max-width:600px){.leitor{padding:0}.l-caixa{border-radius:0;min-height:100vh}.l-barra{border-radius:0}}
@media print{.leitor{display:none!important}}
.topo{background:none;color:var(--tinta);border-bottom:0}
.faixa{padding-bottom:8px}
h1{font-weight:800;letter-spacing:-.04em}
.data{color:var(--suave)}
.pilula{background:var(--cartao);border:1px solid var(--linha);color:var(--tinta)}
.tema{border-color:var(--linha);color:var(--tinta)}
.bento{display:grid;grid-template-columns:repeat(4,1fr);grid-auto-rows:210px;grid-auto-flow:dense;gap:18px}
.grade-t{display:grid;grid-template-columns:repeat(auto-fill,minmax(290px,1fr));grid-auto-rows:300px;grid-auto-flow:dense;gap:18px}
.tile{position:relative;overflow:hidden;border-radius:24px;color:#fff;display:flex;align-items:flex-end;background:linear-gradient(145deg,var(--cor),#0F172A);box-shadow:var(--sombra);transition:transform .2s,box-shadow .2s}
.tile:hover{transform:translateY(-4px);box-shadow:var(--alta)}
.tile>img{position:absolute;inset:0;width:100%;height:100%;object-fit:cover;transition:transform .5s}
.tile:hover>img{transform:scale(1.06)}
.tile:has(>img)::after{content:"";position:absolute;inset:0;background:linear-gradient(to top,rgba(8,12,24,.9),rgba(8,12,24,.1) 70%)}
.tile .in{position:relative;z-index:1;padding:20px;width:100%}
.tile h3{font:800 1.15rem/1.2 SANS;letter-spacing:-.015em;margin:.55rem 0 .3rem;color:#fff}
.tile h3 a::after{content:"";position:absolute;inset:0;z-index:2}
.tile small{opacity:.85;font:600 .76rem SANS}
.tile p{margin:.2rem 0 .6rem;opacity:.92;max-width:52ch;font-size:1.02rem}
.dest{grid-column:span 2;grid-row:span 2}.dest h3{font-size:clamp(1.6rem,2.8vw,2.4rem);line-height:1.1}
.alto{grid-row:span 2}.largo{grid-column:span 2}
.tile.txt .in{padding:24px}.tile.txt h3{font-size:1.3rem}
@media(max-width:1000px){.bento{grid-template-columns:repeat(2,1fr)}}
@media(max-width:600px){.bento{grid-template-columns:1fr;grid-auto-rows:230px}.dest,.largo{grid-column:auto}.alto{grid-row:auto}.grade-t{grid-template-columns:1fr}}
.fontes-grade{display:grid;grid-template-columns:repeat(auto-fill,minmax(360px,1fr));gap:26px;align-items:start}
.fonte-card{background:var(--cartao);border:1px solid var(--linha);border-top:3px solid var(--cor);border-radius:14px;padding:20px 22px;box-shadow:var(--sombra)}
.fonte-card h3{display:flex;justify-content:space-between;align-items:baseline;margin:0 0 8px;font:800 1.1rem SANS}
.fonte-card h3 span{color:var(--suave);font:600 .85rem SANS}
.fonte-card ul{list-style:none;margin:0;padding:0}
.fonte-card li{padding:11px 0;border-top:1px solid var(--linha);font:600 .98rem/1.38 SANS}
.fonte-card li:first-child{border-top:0}
.fonte-card li a:hover{color:var(--cor);text-decoration:underline}
.fonte-card li small{display:block;margin-top:3px;color:var(--suave);font:500 .75rem SANS}
.fonte-card details{border-top:1px solid var(--linha);margin-top:4px}
.fonte-card summary{cursor:pointer;padding:12px 0 4px;font:700 .88rem SANS;color:var(--cor)}
@media(max-width:520px){.fontes-grade{grid-template-columns:1fr}}
:root{--fundo:#fff;--cartao:#fff;--tinta:#111;--suave:#555;--linha:#e5e5e5;--alerta:#e11d48;--sombra:none}
.topo{border-bottom:3px solid var(--tinta)}
.faixa{padding-bottom:14px}
h1{font:800 clamp(1.7rem,4vw,2.4rem)/1 SANS;letter-spacing:-.04em}
h1::after{content:".";color:var(--alerta)}
.abas{border-bottom:1px solid var(--linha)}
.aba{border:0;border-radius:0;background:none;padding:10px 4px;margin-right:14px;font:600 .85rem SANS;border-bottom:2px solid transparent}
.aba:hover{border-color:var(--alerta)}
.aba[aria-selected="true"]{background:none;color:var(--alerta);border-color:var(--alerta)}
.ponto{display:none}
.pilula{border-radius:4px;background:none;font-weight:600}
main{padding-top:28px}
.k{font:800 .72rem SANS;color:var(--alerta);text-transform:uppercase;letter-spacing:.04em}
.meta{font:600 .78rem SANS;color:var(--suave)}
.ed-top{display:grid;grid-template-columns:2fr 1fr;gap:36px;margin-bottom:44px}
.ed-hero,.cd,.row{position:relative;cursor:pointer}
.im{overflow:hidden;border-radius:6px;background:linear-gradient(135deg,var(--cor),#0f172a)}
.im img{width:100%;height:100%;object-fit:cover;display:block;transition:transform .4s}
.ed-hero:hover .im img,.cd:hover .im img{transform:scale(1.04)}
.ed-hero .im{aspect-ratio:16/9}
.ed-hero h2{font:800 clamp(1.9rem,3.6vw,2.8rem)/1.08 SANS;letter-spacing:-.03em;margin:14px 0 10px}
.ed-hero p{color:var(--suave);font-size:1.15rem;line-height:1.55;margin:0 0 10px}
.row{display:grid;grid-template-columns:96px 1fr;gap:14px;padding:14px 0;border-bottom:1px solid var(--linha)}
.row.sem{grid-template-columns:1fr}
.row .im{aspect-ratio:1}
.row h3{font:700 1.02rem/1.28 SANS;margin:3px 0 4px;letter-spacing:-.01em}
.ed-lado .row:first-child{padding-top:0}
.sec-ed{font:800 1.3rem SANS;border-top:3px solid var(--tinta);padding-top:10px;margin:0 0 20px;display:flex;justify-content:space-between;align-items:baseline}
.sec-ed span{font:600 .85rem SANS;color:var(--suave)}
.grade-ed{display:grid;grid-template-columns:repeat(3,1fr);gap:30px 26px;margin-bottom:44px}
.cd .im{aspect-ratio:16/10;margin-bottom:10px}
.cd h3{font:700 1.2rem/1.25 SANS;letter-spacing:-.015em;margin:4px 0 6px}
.cd p{color:var(--suave);font-size:.98rem;line-height:1.5;margin:0 0 8px;display:-webkit-box;-webkit-line-clamp:3;-webkit-box-orient:vertical;overflow:hidden}
.lista-ed{display:grid;grid-template-columns:repeat(2,1fr);column-gap:40px}
:root[data-theme="dark"]{--fundo:#0B1220;--cartao:#121B2E;--tinta:#E8EDF6;--suave:#9AA7BC;--linha:#233049;--alerta:#fb4a6b}
@media(prefers-color-scheme:dark){:root:not([data-theme="light"]){--fundo:#0B1220;--cartao:#121B2E;--tinta:#E8EDF6;--suave:#9AA7BC;--linha:#233049;--alerta:#fb4a6b}}

.h3a::after{content:"";position:absolute;inset:0}
@media(max-width:900px){.ed-top{grid-template-columns:1fr}.grade-ed{grid-template-columns:repeat(2,1fr)}}
@media(max-width:600px){.grade-ed,.lista-ed{grid-template-columns:1fr}}
.l-edit{margin:30px 0 0;padding:22px 26px;border-left:5px solid var(--cor,#D7263D);background:var(--cartao);border-radius:0 14px 14px 0}
.l-edit[hidden]{display:none}
.l-edit h4{font:800 .78rem SANS;letter-spacing:.12em;text-transform:uppercase;color:var(--cor,#D7263D);margin:0 0 12px}
.l-edit p{font-size:1.15rem;line-height:1.7;margin:0 0 1.1rem;max-width:68ch}
.l-edit .l-nota{font:500 .78rem/1.5 SANS;color:var(--suave);margin:0}
.col-chamada{margin:44px 0 0}
.col-grade{display:grid;grid-template-columns:repeat(auto-fit,minmax(300px,1fr));gap:26px}
.col-card{position:relative;background:var(--cartao);border:1px solid var(--linha);border-top:4px solid var(--cor);border-radius:14px;padding:24px 26px;box-shadow:var(--sombra)}
.col-card .k{color:var(--cor)}
.col-card h3{font-size:1.45rem}
.col-card p{color:var(--suave);margin:0 0 .8rem}
.col-assina{font:700 .85rem SANS}
.col-assina span{display:block;font-weight:500;color:var(--suave)}
.col-ler{position:absolute;inset:0;width:100%;background:none;border:0;cursor:pointer}
.coluna{max-width:78ch;margin:0 auto 64px}
.coluna .k{color:var(--cor)}
.coluna h3{font-size:2.1rem;line-height:1.15;margin:.5rem 0 .4rem}
.coluna .col-assina{margin-bottom:22px}
.coluna p{font-size:1.18rem;line-height:1.75;margin:0 0 1.15rem}
.col-nota{font:500 .82rem/1.55 SANS;color:var(--suave);border-top:1px solid var(--linha);padding-top:14px}
""".replace("@@DARK@@", DARK).replace("SANS", SANS)

JS = """
(function(){
 var d=document,h=d.documentElement,abas=[].slice.call(d.querySelectorAll('[role=tab]')),pain=[].slice.call(d.querySelectorAll('.painel'));
 function ir(id,foco,topo){
  if(!d.getElementById('p-'+id))id='capa';
  abas.forEach(function(a){
   var on=a.dataset.id===id;a.setAttribute('aria-selected',on?'true':'false');a.tabIndex=on?0:-1;
   if(on){if(foco)a.focus({preventScroll:true});var b=a.parentNode;b.scrollTo({left:a.offsetLeft-(b.clientWidth-a.offsetWidth)/2,behavior:'smooth'})}
  });
  pain.forEach(function(p){p.hidden=p.id!=='p-'+id});
  try{history.replaceState(null,'','#'+id)}catch(e){}
  if(topo)window.scrollTo({top:0,behavior:'smooth'});
 }
 abas.forEach(function(a,i){
  a.addEventListener('click',function(){ir(a.dataset.id,false,true)});
  a.addEventListener('keydown',function(e){var k=e.key==='ArrowRight'?1:e.key==='ArrowLeft'?-1:0;if(k){e.preventDefault();ir(abas[(i+k+abas.length)%abas.length].dataset.id,true)}});
 });
 [].slice.call(d.querySelectorAll('[data-ir]')).forEach(function(b){b.addEventListener('click',function(){ir(b.dataset.ir,false,true)})});
 addEventListener('hashchange',function(){ir(location.hash.slice(1))});
 ir(location.hash.slice(1)||'capa');
 d.getElementById('tema').addEventListener('click',function(){
  var cur=h.getAttribute('data-theme')||(matchMedia('(prefers-color-scheme: dark)').matches?'dark':'light'),nv=cur==='dark'?'light':'dark';
  h.setAttribute('data-theme',nv);try{localStorage.setItem('jm-tema',nv)}catch(e){}
 });
})();
(function(){
 var d=document,L=d.getElementById('leitor');
 if(!L)return;
 var D=[];try{D=JSON.parse(d.getElementById('dados').textContent)}catch(e){}
 var NL=String.fromCharCode(10),ult=null;
 function q(s){return L.querySelector(s)}
 function el(t,c,x){var e=d.createElement(t);if(c)e.className=c;if(x!=null)e.textContent=x;return e}
 function abrir(i){
  var it=D[i];if(!it)return;
  if(L.hidden)ult=d.activeElement;
  q('.l-caixa').style.setProperty('--cor',it.c);
  var sc=q('.l-secao');sc.textContent=it.s;sc.style.background=it.c;
  q('#l-tit').textContent=it.t;
  q('.l-deck').textContent=it.r;
  var m=q('.l-meta');m.textContent='';m.appendChild(el('span','',it.f));if(it.h)m.appendChild(el('span','',it.h));
  var f=q('.l-midia');f.textContent='';
  if(it.v){var fr=d.createElement('iframe');fr.src='https://www.youtube-nocookie.com/embed/'+it.v;fr.title=it.t;fr.allow='encrypted-media; picture-in-picture';fr.allowFullscreen=true;f.appendChild(fr);f.hidden=false}
  else if(it.i){var im=d.createElement('img');im.src=it.i;im.alt='';im.onerror=function(){f.hidden=true};f.appendChild(im);f.hidden=false}
  else f.hidden=true;
  var tx=q('.l-texto');tx.textContent='';
  (it.d||'').split(NL).filter(function(p){return p.trim()}).forEach(function(p){tx.appendChild(el('p','',p))});
  var ed=q('.l-edit'),et=q('.l-edtexto');et.textContent='';
  (it.e||'').split(NL).filter(function(p){return p.trim()}).forEach(function(p){et.appendChild(el('p','',p))});
  ed.hidden=!it.e;
  q('#l-orig').href=it.l;
  var ls=q('#l-lista');ls.textContent='';var n=0;
  D.forEach(function(o,j){if(j!==+i&&o.s===it.s&&n<6){n++;var b=el('button','',o.t);b.type='button';b.appendChild(el('small','',o.f));b.addEventListener('click',function(){abrir(j)});ls.appendChild(b)}});
  q('.l-mais').hidden=!n;q('.l-mais h3 span').textContent=it.s;
  L.hidden=false;d.body.classList.add('l-aberto');L.scrollTop=0;q('#l-x').focus({preventScroll:true});
 }
 function fechar(){if(L.hidden)return;L.hidden=true;d.body.classList.remove('l-aberto');q('.l-midia').textContent='';if(ult&&ult.focus)ult.focus({preventScroll:true})}
 d.addEventListener('click',function(e){
  if(e.target.closest('#leitor'))return;
  var a=e.target.closest('article[data-i]');
  if(!a||e.metaKey||e.ctrlKey||e.shiftKey||e.altKey||e.button)return;
  e.preventDefault();abrir(a.dataset.i);
 });
 q('#l-x').addEventListener('click',fechar);
 q('.l-fundo').addEventListener('click',fechar);
 d.addEventListener('keydown',function(e){
  if(L.hidden)return;
  if(e.key==='Escape'){fechar();return}
  if(e.key==='Tab'){
   var fs=[].slice.call(L.querySelectorAll('a[href],button')).filter(function(x){return x.offsetParent!==null});
   if(!fs.length)return;var p=fs[0],u=fs[fs.length-1];
   if(e.shiftKey&&d.activeElement===p){e.preventDefault();u.focus()}else if(!e.shiftKey&&d.activeElement===u){e.preventDefault();p.focus()}
  }
 });
})();
"""

LEITOR = """<div class="leitor" id="leitor" role="dialog" aria-modal="true" aria-labelledby="l-tit" hidden>
<div class="l-fundo"></div>
<div class="l-caixa">
<div class="l-barra"><span class="chip l-secao"></span><div class="l-acoes"><a class="btn" id="l-orig" href="#" target="_blank" rel="noopener noreferrer">Read original &#8599;</a><button id="l-x" type="button" aria-label="Close">&#10005;</button></div></div>
<div class="l-grade"><div class="l-main"><h2 id="l-tit"></h2><p class="l-deck"></p><div class="l-meta"></div><figure class="l-midia" hidden></figure><div class="l-texto"></div><section class="l-edit" hidden><h4>Editorial</h4><div class="l-edtexto"></div><p class="l-nota">Analysis written by AI from the facts in the source's feed. It reflects an editorial reading, not reporting. Read the original for the full story.</p></section><p class="l-aviso">Summary written by AI from the source's feed. Read the original for the full story.</p></div>
<aside class="l-mais" hidden><h3>More in <span></span></h3><div id="l-lista"></div></aside></div>
</div></div>"""


def esc(s):
    return html.escape(s or "", quote=True)


def sem_acento(t):
    return unicodedata.normalize("NFD", t or "").encode("ascii", "ignore").decode().lower().strip()


def canonica(secao):
    k = sem_acento(secao)
    for nome in ORDEM:
        if k == nome.lower():
            return nome
    return ALIAS.get(k, "Other")


def cor(secao):
    return SECOES.get(sem_acento(secao), "#475569")


def ha(q, agora):
    if not q:
        return ""
    h = (agora - q).total_seconds() / 3600
    if h < 1:
        return "Just now"
    return f"{int(h)}h ago" if h < 24 else f"{int(h // 24)}d ago"


def foto(it):
    return f'<img src="{esc(it["imagem"])}" alt="" loading="lazy" onerror="this.remove()">' if it.get("imagem") else ""


def miolo(it, tag):
    hora = f'<span>{esc(it["hora"])}</span>' if it.get("hora") else ""
    return (f'<div class="corpo"><span class="chip">{esc(it["secao"])}</span>'
            f'<{tag}><a href="{esc(it["link"])}">{esc(it["titulo"])}</a></{tag}>'
            f'<p>{esc(it["resumo"])}</p><div class="rodape"><span>{esc(it["fonte"])}</span>{hora}</div></div>')


def cartao(it, classe="card"):
    sem = "" if it.get("imagem") else " sem"
    return f'<article class="{classe}{sem}" style="--cor:{cor(it["secao"])}" data-i="{it["_i"]}">{foto(it)}{miolo(it, "h3")}</article>'


def hero(it):
    return f'<article class="hero" style="--cor:{cor(it["secao"])}" data-i="{it["_i"]}">{foto(it)}{miolo(it, "h2")}</article>'


def aba(id_, nome, cor_, n, ativa=False):
    return (f'<button class="aba" type="button" role="tab" id="aba-{id_}" data-id="{id_}" aria-controls="p-{id_}" '
            f'aria-selected="{"true" if ativa else "false"}" style="--cor:{cor_}"><i class="ponto"></i>{esc(nome)}'
            f'<span class="n">{n}</span></button>')


def tile(it, extra="", longo=False):
    sem = "" if it.get("imagem") else " txt"
    p = f'<p>{esc(it["resumo"])}</p>' if longo else ""
    hora = f' · {esc(it["hora"])}' if it.get("hora") else ""
    return (f'<article class="tile {extra}{sem}" style="--cor:{cor(it["secao"])}" data-i="{it["_i"]}">{foto(it)}'
            f'<div class="in"><span class="chip">{esc(it["secao"])}</span>'
            f'<h3><a href="{esc(it["link"])}">{esc(it["titulo"])}</a></h3>{p}<small>{esc(it["fonte"])}{hora}</small></div></article>')


def im(it, cls="im"):
    return f'<div class="{cls}">{foto(it)}</div>' if it.get("imagem") else ""


def meta(it):
    hora = f' · {esc(it["hora"])}' if it.get("hora") else ""
    return f'<div class="meta">{esc(it["fonte"])}{hora}</div>'


def ed_hero(it):
    return (f'<article class="ed-hero" style="--cor:{cor(it["secao"])}" data-i="{it["_i"]}">'
            f'<div class="im">{foto(it)}</div><div class="k" style="margin-top:14px">{esc(it["secao"])}</div>'
            f'<h2><a class="h3a" href="{esc(it["link"])}">{esc(it["titulo"])}</a></h2><p>{esc(it["resumo"])}</p>{meta(it)}</article>')


def ed_row(it):
    sem = "" if it.get("imagem") else " sem"
    return (f'<article class="row{sem}" style="--cor:{cor(it["secao"])}" data-i="{it["_i"]}">{im(it)}'
            f'<div><div class="k">{esc(it["secao"])}</div><h3><a class="h3a" href="{esc(it["link"])}">{esc(it["titulo"])}</a></h3>{meta(it)}</div></article>')


def ed_card(it):
    return (f'<article class="cd" style="--cor:{cor(it["secao"])}" data-i="{it["_i"]}">{im(it)}'
            f'<div class="k">{esc(it["secao"])}</div><h3><a class="h3a" href="{esc(it["link"])}">{esc(it["titulo"])}</a></h3>'
            f'<p>{esc(it["resumo"])}</p>{meta(it)}</article>')


def bloco_edicao(lista):
    """Layout da Front page: manchete grande, lista ao lado, destaques, restante.
    A capa e cada aba de seção usam exatamente este bloco."""
    if not lista:
        return ""
    topo = (f'<div class="ed-top">{ed_hero(lista[0])}<div class="ed-lado">'
            + "".join(ed_row(i) for i in lista[1:6]) + '</div></div>')
    if lista[6:18]:
        topo += '<div class="sec-ed">Top stories</div><div class="grade-ed">' + "".join(ed_card(i) for i in lista[6:18]) + '</div>'
    if lista[18:]:
        topo += (f'<div class="sec-ed">More stories<span>{len(lista) - 18} more</span></div>'
                 '<div class="lista-ed">' + "".join(ed_row(i) for i in lista[18:]) + '</div>')
    return topo


def painel_secao(nome, lista):
    id_ = sem_acento(nome)
    return (f'<section class="painel" id="p-{id_}" role="tabpanel" aria-labelledby="aba-{id_}" style="--cor:{cor(nome)}">'
            f'<div class="cab-secao"><h2>{esc(nome)}</h2><span>{len(lista)} {"story" if len(lista) == 1 else "stories"}</span></div>'
            f'{bloco_edicao(lista)}</section>')


def painel_todas(todas, agora):
    blocos = []
    for g in todas:
        lis = []
        for it in g["itens"]:
            hora = ha(it["q"], agora)
            peq = f"<small>{esc(hora)}</small>" if hora else ""
            lis.append(f'<li><a href="{esc(it["l"])}" target="_blank" rel="noopener noreferrer">{esc(it["t"])}</a>{peq}</li>')
        resto = lis[10:]
        mais = f'<details><summary>Show {len(resto)} more</summary><ul>{"".join(resto)}</ul></details>' if resto else ""
        blocos.append(f'<section class="fonte-card"><h3>{esc(g["nome"])} <span>{len(lis)}</span></h3>'
                      f'<ul>{"".join(lis[:10])}</ul>{mais}</section>')
    total = sum(len(g["itens"]) for g in todas)
    return (f'<section class="painel" id="p-todas" role="tabpanel" aria-labelledby="aba-todas" style="--cor:#475569">'
            f'<div class="cab-secao"><h2>All headlines</h2><span>{total} headlines from {len(todas)} sources</span></div>'
            f'<div class="fontes-grade">{"".join(blocos)}</div></section>')


def pagina(itens, agora, todas=None, colunas=None):
    # garantia final: a capa sai misturada mesmo se a seleção vier agrupada
    itens = ordenar_capa(itens)
    quando = f"{DIAS[agora.weekday()]}, {MESES[agora.month - 1]} {agora.day}, {agora.year}"
    for it in itens:
        it["secao"] = canonica(it.get("secao"))
        it["hora"] = ha(it.get("quando"), agora)
    for n, it in enumerate(itens):
        it["_i"] = n
    dados = [{"t": i["titulo"], "r": i["resumo"], "d": i.get("detalhe") or "", "s": i["secao"], "c": cor(i["secao"]),
              "f": i["fonte"], "h": i.get("hora", ""), "l": i["link"], "i": i.get("imagem", ""), "v": video_id(i), "e": i.get("editorial") or ""}
             for i in itens]
    dados_json = json.dumps(dados, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c").replace("\u2028", "\\u2028")
    capa = itens[:OPC["total_itens"]]
    minutos = max(1, round(sum(len((i["titulo"] + " " + i["resumo"]).split()) for i in capa) / 200))
    capa = itens
    topo = bloco_edicao(capa)
    if colunas:
        topo += chamada_colunistas(colunas)
    grade = ""
    # uma notícia pode aparecer em duas abas (ex.: política do Brasil em Brazil e Politics)
    grupos = {n: [i for i in itens if i["secao"] == n or n in i.get("tambem", [])] for n in ORDEM}
    grupos = {n: l for n, l in grupos.items() if l}
    abas = aba("capa", "Front page", "#D7263D", len(capa), True) + "".join(
        aba(sem_acento(n), n, cor(n), len(l)) for n, l in grupos.items())
    paineis = (f'<section class="painel" id="p-capa" role="tabpanel" aria-labelledby="aba-capa" style="--cor:#D7263D">'
               f'{topo}{grade}</section>') + "".join(painel_secao(n, l) for n, l in grupos.items())
    if colunas:
        abas += aba("colunistas", "Columnists", "#92400E", len(colunas))
        paineis += painel_colunistas(colunas)
    if todas:
        abas += aba("todas", "All headlines", "#475569", sum(len(g["itens"]) for g in todas))
        paineis += painel_todas(todas, agora)
    return f"""<!doctype html><html lang="en" class="no-js"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><meta name="color-scheme" content="light dark">
<title>{esc(OPC["titulo"])} – {quando}</title>
<script>document.documentElement.className="js";try{{var v=localStorage.getItem("jm-tema");if(v)document.documentElement.setAttribute("data-theme",v)}}catch(e){{}}</script>
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Inter:wght@500;600;700;800&family=Source+Serif+4:wght@400;600&display=swap">
<style>{CSS}</style></head><body>
<header class="topo"><div class="faixa"><div><h1>{esc(OPC["titulo"])}</h1><span class="data">{quando}</span></div>
<div class="metas"><span class="pilula">{len(itens)} stories</span><span class="pilula">{minutos} min front page</span>
<button class="tema" id="tema" type="button" aria-label="Switch between light and dark theme">&#9680;</button></div></div></header>
<nav class="abas" aria-label="Sections"><div class="abas-in" role="tablist">{abas}</div></nav>
<main>{paineis}</main>
<footer>Edition assembled at {agora:%H:%M} (Brasília time) with Gemini summaries. Always check the original source.</footer>
{LEITOR}
<script type="application/json" id="dados">{dados_json}</script>
<script>{JS}</script></body></html>"""



def titulo_norm(t):
    """Título normalizado para deduplicação: sem acento, minúsculas, sem pontuação."""
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]", " ", sem_acento(t))).strip()


def deduplicar(finais):
    """Remove títulos exatos repetidos (mesma manchete de fontes diferentes)
    e links repetidos, mantendo a primeira ocorrência (a mais importante)."""
    vistos_t, vistos_l, limpos = set(), set(), []
    for it in finais:
        nt = titulo_norm(it["titulo"])
        if (nt and nt in vistos_t) or it["link"] in vistos_l:
            continue
        vistos_t.add(nt)
        vistos_l.add(it["link"])
        limpos.append(it)
    if len(limpos) < len(finais):
        print(f"Deduplicação: {len(finais) - len(limpos)} duplicatas removidas.")
    return limpos


IA_RE = re.compile(
    r"artificial intelligence|\bAI\b|machine learning|large language model|\bLLM\b|chatbot|"
    r"generative|neural network|OpenAI|Anthropic|DeepMind|ChatGPT|Claude|Gemini|Copilot|"
    r"Hugging Face|Nvidia|inteligência artificial", re.I)


def eh_ia(it):
    return bool(it.get("ia")) or bool(IA_RE.search(it["titulo"] + " " + it.get("resumo", "")))


def completar_ia(finais, coletados, ids_usados):
    """Technology com pelo menos metade de IA: puxa histórias de IA já coletadas
    até a fração configurada, sem inventar notícia e sem derrubar o mínimo da seção."""
    fracao = float(OPC.get("fracao_ia_technology", 0.5))
    tech = [i for i in finais if i["secao"] == "Technology"]
    ia = sum(1 for i in tech if eh_ia(i))
    # cada história de IA adicionada também aumenta o total da seção
    falta = 0
    while tech and (ia + falta) < fracao * (len(tech) + falta):
        falta += 1
    if not falta:
        print(f"Technology: {len(tech)} histórias, {ia} de IA.")
        return []
    titulos = {titulo_norm(i["titulo"]) for i in finais}
    sem_data = datetime.datetime.min.replace(tzinfo=datetime.timezone.utc)
    candidatos = sorted(
        [i for i in coletados if i["id"] not in ids_usados and eh_ia(i)
         and titulo_norm(i["titulo"]) not in titulos],
        key=lambda i: (i.get("hint") != "Technology", i.get("extra", False),
                       -(i.get("quando") or sem_data).timestamp()))[:falta + 12]
    novos = []
    if candidatos:
        extra = complementar(candidatos, {i["id"] for i in candidatos})
        for it in candidatos:
            if len(novos) >= falta:
                break
            e = extra.get(it["id"], {})
            secao = canonica(e.get("secao") or it.get("hint"))
            if secao != "Technology":
                continue
            titulo = e.get("titulo") or it["titulo"]
            if titulo_norm(titulo) in titulos:
                continue
            titulos.add(titulo_norm(titulo))
            novos.append({**it, "titulo": titulo, "resumo": e.get("resumo") or it["resumo"][:240],
                          "secao": secao, "tambem": tambem_de(e, secao)})
            ids_usados.add(it["id"])
    print(f"Technology: {len(tech) + len(novos)} histórias, {ia + len(novos)} de IA "
          f"(meta {int(fracao * 100)}%).")
    return novos


COLUNISTAS = [
    {"nome": "Marcus Hale", "editoria": "Washington",
     "tema": "United States politics and the actions of the U.S. government: the White House, "
             "Congress, federal agencies, regulation, taxes, spending and elections",
     "busca": re.compile(r"Trump|White House|Congress|Senate|House of Representatives|Pentagon|"
                         r"Washington|federal|president|administration|Republican|Democrat|"
                         r"Supreme Court|governor|election", re.I)},
    {"nome": "Victor Kane", "editoria": "World Conflicts",
     "tema": "world conflicts and geopolitics: wars, military operations, deterrence, "
             "alliances and rival powers",
     "busca": re.compile(r"war|conflict|military|troops|strike|missile|invasion|ceasefire|"
                         r"Ukraine|Russia|Gaza|Israel|Iran|China|Taiwan|NATO|North Korea|"
                         r"drone|army|navy|defen[cs]e", re.I)},
]


def prompt_coluna(col, itens):
    linhas = "\n".join(
        f'[{i["id"]}] ({i["fonte"]}) {i["titulo"]} :: {i.get("detalhe") or i.get("texto") or i["resumo"]}'
        for i in itens)
    return f"""You are {col["nome"]}, a columnist for a daily English-language newspaper, writing the "{col["editoria"]}" column about {col["tema"]}.
Write today's opinion column in English: a headline ("titulo", up to 90 characters) and the column text ("texto", 350 to 500 words, 5 to 7 paragraphs separated by a blank line).
Base the column ONLY on facts in the stories below; never invent numbers, quotes or events. Build the argument around the most important developments of the day in your beat, not a summary of every story.
Your perspective is right-leaning, and the reader knows it: skeptical of big government, bureaucracy and regulation; pro free markets, lower taxes and fiscal discipline; strong national defense and American interests first; law and order; skeptical of international institutions and of media consensus. Argue firmly but soberly: no insults, no slogans, no name-calling. Make clear this is opinion and analysis, not reporting.
Reply ONLY with JSON: {{"itens":[{{"titulo":"...","texto":"..."}}]}}

STORIES:
{linhas}"""


def gerar_colunas(finais):
    """Uma coluna por colunista, a partir das notícias da própria edição.
    Se uma falhar, a edição sai sem ela; nunca quebra a geração."""
    colunas = []
    for col in COLUNISTAS:
        base = [i for i in finais if not i.get("video")
                and col["busca"].search(i["titulo"] + " " + i.get("resumo", ""))][:8]
        if len(base) < 3:
            base = [i for i in finais if not i.get("video")][:8]
        try:
            e = gemini(prompt_coluna(col, base))[0]
            titulo, texto = (e.get("titulo") or "").strip(), (e.get("texto") or "").strip()
            if titulo and len(texto.split()) >= 120:
                colunas.append({**col, "titulo": titulo, "texto": texto})
                print(f"Coluna de {col['nome']} ({col['editoria']}): {len(texto.split())} palavras.")
            else:
                print(f"[aviso] coluna de {col['nome']} veio curta demais; edição sai sem ela.")
        except Exception as ex:
            print(f"[aviso] coluna de {col['nome']} não gerada: {ex}")
    return colunas


def chamada_colunistas(colunas):
    """Bloco de chamada na Front page, sem redesenhar a capa."""
    cards = ""
    for c in colunas:
        trecho = " ".join(c["texto"].split()[:28]) + "…"
        cards += (f'<article class="col-card" style="--cor:#92400E"><div class="k">Opinion · {esc(c["editoria"])}</div>'
                  f'<h3>{esc(c["titulo"])}</h3><p>{esc(trecho)}</p>'
                  f'<div class="col-assina">{esc(c["nome"])}<span>{esc(c["editoria"])} columnist</span></div>'
                  f'<button class="col-ler" type="button" data-ir="colunistas" '
                  f'aria-label="Read the {esc(c["editoria"])} column by {esc(c["nome"])}"></button></article>')
    return f'<div class="col-chamada"><div class="sec-ed">Columnists</div><div class="col-grade">{cards}</div></div>'


def painel_colunistas(colunas):
    blocos = ""
    for c in colunas:
        paras = "".join(f"<p>{esc(p)}</p>" for p in c["texto"].split("\n") if p.strip())
        blocos += (f'<article class="coluna" style="--cor:#92400E"><div class="k">Opinion · {esc(c["editoria"])}</div>'
                   f'<h3>{esc(c["titulo"])}</h3>'
                   f'<div class="col-assina">{esc(c["nome"])}<span>{esc(c["editoria"])} columnist</span></div>'
                   f'{paras}<p class="col-nota">Opinion column written by AI from the facts in this '
                   f'edition\'s stories. It is analysis from a right-leaning perspective, not reporting; '
                   f'the headlines in this newspaper are written impartially.</p></article>')
    return (f'<section class="painel" id="p-colunistas" role="tabpanel" aria-labelledby="aba-colunistas" '
            f'style="--cor:#92400E"><div class="cab-secao"><h2>Columnists</h2>'
            f'<span>{len(colunas)} {"column" if len(colunas) == 1 else "columns"}</span></div>{blocos}</section>')


def tambem_de(e, secao):
    """Abas extras em que a notícia também aparece: Brasil fora da seção Brazil,
    e notícias de espaço também na aba Science."""
    extras = []
    if e.get("brasil") and secao != "Brazil":
        extras.append("Brazil")
    if secao == "Space":
        extras.append("Science")
    return extras


def contagem_secoes(finais):
    cont = {}
    for it in finais:
        for s in [it["secao"]] + it.get("tambem", []):
            cont[s] = cont.get(s, 0) + 1
    return cont


def ordenar_capa(finais, tamanho=None, teto=5):
    """Ordem da Front page garantida por código, não só pelo prompt.

    O item 1 continua sendo a manchete principal do dia (o primeiro da
    seleção). As posições seguintes da capa (primeiros `tamanho`, padrão
    total_itens=30) são distribuídas entre as seções: nenhuma seção passa
    de `teto` histórias na capa e nenhuma seção aparece duas vezes seguidas
    enquanto houver alternativa — a capa nunca sai agrupada por seção nem
    dominada por uma só, e nenhuma seção tem tratamento especial.
    A ordem editorial original continua pesando: cada repetição de uma
    seção já presente na capa custa uma penalidade, então uma história
    importante de uma seção repetida ainda entra, só não em bloco.
    O restante da lista também é intercalado (sem blocos de uma seção só),
    o que mantém as abas na mesma ordem relativa dentro de cada seção.
    As cotas mínimas das abas não mudam: isto só reordena, não corta nada.
    Se faltar coleta de outras seções, o teto é relaxado para não deixar
    a capa curta."""
    if len(finais) < 2:
        return list(finais)
    tamanho = min(tamanho or OPC.get("total_itens", 30), len(finais))
    teto = int(OPC.get("teto_secao_capa", teto))
    penalidade = 20

    def secao(it):
        return canonica(it.get("secao"))

    # idempotente: capa já misturada e dentro do teto não é reordenada
    # (main() ordena e pagina() confere; a segunda passada não desloca nada)
    capa_atual = [secao(it) for it in finais[:tamanho]]
    cont_atual = {}
    for s in capa_atual:
        cont_atual[s] = cont_atual.get(s, 0) + 1
    if (max(cont_atual.values(), default=0) <= teto
            and all(a != b for a, b in zip(capa_atual, capa_atual[1:]))):
        # capa preservada como está; só o restante é intercalado abaixo
        ordenados = list(finais[:tamanho])
        restantes = list(enumerate(finais))[tamanho:]
        cont_capa = cont_atual
    else:
        restantes = list(enumerate(finais))
        ordenados = [restantes.pop(0)[1]]  # manchete principal do dia
        cont_capa = {secao(ordenados[0]): 1}
    while len(ordenados) < tamanho and restantes:
        ultima = secao(ordenados[-1])
        elegiveis = [(n, it) for n, it in restantes
                     if cont_capa.get(secao(it), 0) < teto and secao(it) != ultima]
        if not elegiveis:  # só restou a mesma seção: relaxa o "não repetir"
            elegiveis = [(n, it) for n, it in restantes if cont_capa.get(secao(it), 0) < teto]
        if not elegiveis:  # coleta curta demais: relaxa o teto, capa não fica curta
            elegiveis = restantes
        escolhido = min(elegiveis, key=lambda par: (par[0] + penalidade * cont_capa.get(secao(par[1]), 0), par[0]))
        restantes.remove(escolhido)
        ordenados.append(escolhido[1])
        cont_capa[secao(escolhido[1])] = cont_capa.get(secao(escolhido[1]), 0) + 1
    # restante intercalado: penaliza seção que já apareceu nas últimas 12
    while restantes:
        recentes = [secao(it) for it in ordenados[-12:]]
        ultima = secao(ordenados[-1])
        elegiveis = [(n, it) for n, it in restantes if secao(it) != ultima] or restantes
        escolhido = min(elegiveis, key=lambda par: (par[0] + penalidade * recentes.count(secao(par[1])), par[0]))
        restantes.remove(escolhido)
        ordenados.append(escolhido[1])
    return ordenados


def completar_cotas(finais, coletados, ids_usados):
    """Garante o mínimo por seção puxando do que já foi coletado (janela de 48h).
    Nunca inventa notícia: se a coleta não tiver o suficiente, a seção fica menor
    e o relatório da geração mostra o faltante."""
    minimos = OPC.get("minimo_por_secao", {})
    cont = contagem_secoes(finais)
    faltam = {s: q - cont.get(s, 0) for s, q in minimos.items() if cont.get(s, 0) < q}
    if not faltam:
        return []
    sem_data = datetime.datetime.min.replace(tzinfo=datetime.timezone.utc)
    novos, vistos = [], set()
    for rodada in range(3):
        faltam = {s: q - cont.get(s, 0) for s, q in minimos.items() if cont.get(s, 0) < q}
        if not faltam:
            break
        disponiveis = [i for i in coletados if i["id"] not in ids_usados and i["id"] not in vistos]
        candidatos = []
        for secao, falta in faltam.items():
            # primeiro as fontes daquela seção; depois o resto, mais recentes antes
            ordenados = sorted(disponiveis, key=lambda i: (i.get("hint") != secao, i.get("extra", False),
                                                            -(i.get("quando") or sem_data).timestamp()))
            for it in ordenados[:falta + 10]:
                if it["id"] not in vistos:
                    vistos.add(it["id"])
                    candidatos.append(it)
        if not candidatos:
            break
        extra = complementar(candidatos, {i["id"] for i in candidatos})
        titulos = {titulo_norm(i["titulo"]) for i in finais} | {titulo_norm(i["titulo"]) for i in novos}
        for it in candidatos:
            e = extra.get(it["id"], {})
            if titulo_norm(e.get("titulo") or it["titulo"]) in titulos:
                continue
            titulos.add(titulo_norm(e.get("titulo") or it["titulo"]))
            secao = canonica(e.get("secao") or it.get("hint"))
            tambem = tambem_de(e, secao)
            # só entra se ajuda alguma seção abaixo do mínimo
            if not any(cont.get(s, 0) < minimos.get(s, 0) for s in [secao] + tambem):
                continue
            novos.append({**it, "titulo": e.get("titulo") or it["titulo"],
                          "resumo": e.get("resumo") or it["resumo"][:240], "secao": secao, "tambem": tambem})
            ids_usados.add(it["id"])
            for s in [secao] + tambem:
                cont[s] = cont.get(s, 0) + 1
    for s, q in minimos.items():
        if cont.get(s, 0) < q:
            print(f"[aviso] seção {s} ficou com {cont.get(s, 0)} notícias (mínimo {q}); "
                  "a coleta não tinha mais itens aproveitáveis.")
    return novos


def gerar_detalhes(finais, lote=25):
    """Texto de leitura interno para TODAS as notícias selecionadas, em lotes.
    Quem falhar numa rodada é tentado de novo; no fim, ninguém fica sem texto."""
    det, pend = {}, list(finais)
    for rodada in range(3):
        for k in range(0, len(pend), lote):
            try:
                for e in gemini(prompt_detalhe(pend[k:k + lote])):
                    try:
                        txt = (e.get("detalhe") or "").strip()
                        if txt:
                            det[int(re.sub(r"\D", "", str(e.get("id"))))] = txt
                    except ValueError:
                        pass
            except Exception as ex:
                print(f"[aviso] detalhes rodada {rodada + 1} lote {k // lote + 1} falhou: {ex}")
        pend = [i for i in pend if i["id"] not in det]
        if not pend:
            break
    for it in finais:
        # último recurso: o resumo curto vira o texto do leitor (nunca vazio)
        it["detalhe"] = det.get(it["id"]) or it["resumo"]
    print(f"Textos de leitura: {len(det)} gerados pela IA, "
          f"{len(finais) - len(det)} com o resumo curto, de {len(finais)} selecionadas.")


def main():
    coletados = []
    for k, f in enumerate(CFG["fontes"]):
        itens = []
        try:
            itens = ler_youtube(f) if f.get("youtube") else ler_feed(f)
        except Exception as e:
            print(f"[aviso] feed de {f['nome']} falhou: {e}")
        if len(itens) < 3 and f.get("plano_b"):
            try:
                itens = ler_pagina(f)
                print(f"[aviso] {f['nome']}: usando plano B ({len(itens)} manchetes)")
            except Exception as e:
                print(f"[aviso] plano B de {f['nome']} falhou: {e}")
        print(f"{f['nome']}: {len(itens)} itens ({sum(1 for i in itens if i.get('extra'))} extras)")
        for it in itens:
            it["src"] = k
        coletados += itens
    if not coletados:
        sys.exit("Nenhum item coletado; a edição anterior continua no ar.")
    for n, it in enumerate(coletados):
        it["id"] = n
    por_id, usados, finais = {i["id"]: i for i in coletados}, set(), []
    principais = [i for i in coletados if not i.get("extra")]
    escolhidos = gemini(prompt(principais, OPC.get("total_abas", 80), OPC["total_itens"]))
    print(f"Gemini devolveu {len(escolhidos)} itens.")
    for e in escolhidos:
        try:
            base = por_id.get(int(re.sub(r"\D", "", str(e.get("id")))))
        except ValueError:
            base = None
        if base and base["id"] not in usados:
            usados.add(base["id"])
            secao = canonica(e.get("secao"))
            finais.append({**base, "titulo": e.get("titulo") or base["titulo"],
                           "resumo": e.get("resumo") or base["resumo"], "secao": secao,
                           "tambem": tambem_de(e, secao)})
    if len(finais) < 5:
        sys.exit("O Gemini devolveu itens de menos; a edição anterior continua no ar.")
    # manchetes obrigatórias: as N mais recentes de cada fonte entram sempre
    # (N por fonte no fontes.json; senão o padrão das configurações)
    contagem, obrig = {}, []
    ids_final = {i["id"] for i in finais}
    for it in principais:
        contagem[it["src"]] = contagem.get(it["src"], 0) + 1
        n_obrig = CFG["fontes"][it["src"]].get("obrigatorias", OPC.get("obrigatorias_por_fonte", 2))
        if contagem[it["src"]] <= n_obrig and it["id"] not in ids_final:
            obrig.append(it)
    obrig_ids = {i["id"] for i in obrig}
    resto = [i for i in coletados if i["id"] not in ids_final and i["id"] not in obrig_ids]
    extra = complementar(obrig + resto, obrig_ids)
    for it in obrig:
        e = extra.get(it["id"], {})
        secao = canonica(e.get("secao") or it.get("hint"))
        finais.append({**it, "titulo": e.get("titulo") or it["titulo"], "resumo": e.get("resumo") or (e.get("titulo") if PT.search(it["resumo"]) else it["resumo"][:240]),
                       "secao": secao, "tambem": tambem_de(e, secao)})
    finais = deduplicar(finais)
    # cotas mínimas por seção (todas iguais; Culture e Video sem mínimo)
    ids_usados = {i["id"] for i in finais}
    novos = completar_cotas(finais, coletados, ids_usados)
    if novos:
        # cotas entram no fim da lista editorial; quem monta a capa misturada
        # é ordenar_capa(), então nenhum bloco de seção sobe para a capa
        finais += novos
    novos_ia = completar_ia(finais, coletados, ids_usados)
    if novos_ia:
        finais += novos_ia
    resto = [i for i in resto if i["id"] not in ids_usados]
    print(f"Selecionadas: {len(finais)} | por seção: {contagem_secoes(finais)}")
    # editoriais continuam sendo as histórias mais importantes da seleção,
    # antes de a capa ser misturada por seção
    cand_editoriais = [i for i in finais if not i.get("video")][:3]
    finais = ordenar_capa(finais)
    capa_cont = {}
    for it in finais[:OPC["total_itens"]]:
        capa_cont[it["secao"]] = capa_cont.get(it["secao"], 0) + 1
    print(f"Capa (primeiros {OPC['total_itens']}) por seção: {capa_cont}")
    titulos = {i["id"]: i["titulo"] for i in finais}
    for it in resto:
        titulos[it["id"]] = extra.get(it["id"], {}).get("titulo") or it["titulo"]
    print(f"Obrigatórias adicionadas: {len(obrig)} | só manchetes: {len(resto)}")
    vistas = set()
    for n, it in enumerate(finais):
        if it["imagem"] in vistas:
            it["imagem"] = ""
        if not it["imagem"] and n < OPC["total_itens"]:
            it["imagem"] = og_image(it["link"])
            if it["imagem"] in vistas:
                it["imagem"] = ""
        if it["imagem"]:
            vistas.add(it["imagem"])
    gerar_detalhes(finais)
    n_ed = max(0, min(int(OPC.get("editoriais", 3)), 3))
    edit = {}
    if n_ed:
        try:
            cand = cand_editoriais[:n_ed]
            for e in gemini(prompt_editorial(cand)):
                try:
                    edit[int(re.sub(r"\D", "", str(e.get("id"))))] = (e.get("editorial") or "").strip()
                except ValueError:
                    pass
            print(f"Editoriais gerados: {sum(1 for v in edit.values() if v)}")
        except Exception as e:
            print(f"[aviso] editoriais não gerados: {e}")
    for it in finais:
        it["editorial"] = edit.get(it["id"], "")
    colunas = gerar_colunas(finais)
    agora = datetime.datetime.now(ZoneInfo("America/Sao_Paulo"))
    por_fonte = {}
    for it in coletados:
        por_fonte.setdefault(it["fonte"], []).append(it)
    sem_data = datetime.datetime.min.replace(tzinfo=datetime.timezone.utc)
    todas = []
    for nome, lst in por_fonte.items():
        vistos_l, linhas = set(), []
        for it in sorted(lst, key=lambda x: x.get("quando") or sem_data, reverse=True):
            if it["link"] not in vistos_l:
                vistos_l.add(it["link"])
                linhas.append({"t": titulos.get(it["id"], it["titulo"]), "l": it["link"], "q": it.get("quando")})
        todas.append({"nome": nome, "itens": linhas})
    por_src, outras = {}, []
    for it in resto:
        por_src.setdefault(it["src"], []).append(it)
    for rodada in range(3):
        for k in sorted(por_src):
            if rodada < len(por_src[k]) and len(outras) < 15:
                outras.append({"t": titulos[por_src[k][rodada]["id"]], "f": por_src[k][rodada]["fonte"]})
    saida = pagina(finais, agora, todas, colunas)
    os.makedirs(os.path.join(RAIZ, "docs"), exist_ok=True)
    json.dump({"itens": [{"t": i["titulo"], "r": i["resumo"], "d": i.get("detalhe", ""), "e": i.get("editorial", ""), "s": i["secao"], "f": i["fonte"]}
                         for i in finais], "outras": outras,
               "colunas": [{"nome": c["nome"], "editoria": c["editoria"], "titulo": c["titulo"], "texto": c["texto"]} for c in colunas]},
              open(os.path.join(RAIZ, "docs", "noticias.json"), "w", encoding="utf-8"), ensure_ascii=False)
    os.makedirs(os.path.join(RAIZ, "docs", "edicoes"), exist_ok=True)
    # duas edições por dia: arquivo da manhã e da tarde, sem uma apagar a outra;
    # o arquivo só com a data continua existindo e guarda a edição mais recente
    turno = "manha" if agora.hour < 12 else "tarde"
    for caminho in ("index.html", f"edicoes/{agora:%Y-%m-%d}.html", f"edicoes/{agora:%Y-%m-%d}-{turno}.html"):
        open(os.path.join(RAIZ, "docs", caminho), "w", encoding="utf-8").write(saida)
    print(f"Edição de {agora:%d/%m/%Y} ({turno}) pronta com {len(finais)} notícias.")


if __name__ == "__main__":
    main()
