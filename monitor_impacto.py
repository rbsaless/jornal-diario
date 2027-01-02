#!/usr/bin/env python3
"""Monitor de notícia de impacto do The Morning Paper.

A cada 30 minutos lê só os títulos novos das fontes gerais/rápidas (RSS,
sem IA na triagem: custo zero quando nada acontece). Se um fato de impacto
aparecer em várias fontes ao mesmo tempo, chama o Gemini uma vez para
confirmar e escrever a manchete principal nova (texto longo de leitura,
300-450 palavras, + opinião curta dos dois colunistas fixos) e as 5
relacionadas da coluna da direita da capa. Atualização cirúrgica: só a manchete principal
e a coluna lateral (5 itens) mudam; o resto da edição fica intacto.
A próxima edição completa (6h/18h) volta ao fluxo normal e o impacto sai.

Uso:
  python monitor_impacto.py            # produção: atualiza docs/ se houver impacto novo
  python monitor_impacto.py --teste    # não publica: gera docs/impacto-teste.html
  python monitor_impacto.py --simular  # triagem real, Gemini simulado (sem chave/custo)
"""
import concurrent.futures, datetime, hashlib, html, json, os, re, sys, time
import urllib.error, urllib.request
import xml.etree.ElementTree as ET
from zoneinfo import ZoneInfo

RAIZ = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, RAIZ)
import gerar_jornal as gj  # reaproveita parsing, cores, limpeza e modelos

TZ = ZoneInfo("America/Sao_Paulo")
# só fontes gerais e rápidas na triagem (impacto = mundo/Brasil/política/economia/Coreias)
SECOES_TRIAGEM = {"World", "Brazil", "Politics", "Economy", "Koreas"}
TIMEOUT_FONTE = 6          # segundos por fonte; fonte lenta é pulada nesta rodada
JANELA_HORAS = 3           # só fato recente entra
TETO_GEMINI_DIA = int(os.environ.get("IMPACTO_TETO_GEMINI_DIA", "40"))
ESTADO = os.path.join(RAIZ, "docs", "impacto.json")

# palavras-sinal de impacto (inglês e português), peso por gravidade
SINAIS = [
    (3, r"airstrike|air strike|bombardeio|ataque aéreo|missile strike|ataque com míssil|"
        r"invasion|invasão|invades|invade|declar\w+ war|declara\w* guerra|nuclear (strike|attack|weapon)|"
        r"terrorist attack|atentado terrorista|mass shooting|tiroteio em massa|coup d|golpe de estado"),
    (2, r"bombing|explosion|explosão|explode|blast|missile|míssil|misseis|mísseis|drone attack|"
        r"ataque|attack|offensive|ofensiva|earthquake|terremoto|tsunami|hurricane|furacão|"
        r"assassinat\w+|assassinato|killed in|mortos em|hostage|reféns|refens|evacuat\w+|evacua\w+|"
        r"airspace closed|espaço aéreo fechado|state of emergency|estado de emergência|"
        r"ceasefire|cessar-fogo|retaliat\w+|retalia\w+|shelling|artillery|artilharia"),
    (1, r"war|guerra|conflict|conflito|military|militar|troops|tropas|sirens|sirenes|"
        r"casualties|vítimas|vitimas|wounded|feridos|dead|mortos|strikes|bombarde\w+"),
]
SINAIS = [(p, re.compile(rx, re.I)) for p, rx in SINAIS]
STOP = set("the and for with from that this after over under into says said will have has are was were "
           "uma para com que dos das pelo pela sobre após apos como mais não nao seu sua seus suas "
           "news live update updates breaking report reports segundo afirma diz sobre entre".split())


def tokens(titulo):
    return {t for t in re.findall(r"[a-zà-ÿ]{4,}", gj.sem_acento(titulo)) if t not in STOP}

# entidades canônicas EN/PT: mesmo fato em línguas diferentes agrupa junto
ENTIDADES = {
    "iran": r"iran|ira\b|tehran|teera", "israel": r"israel|netanyahu|tel aviv",
    "usa": r"\bus\b|eua|united states|estados unidos|trump|washington|pentagon|pentagono",
    "cuba": r"cuba|havana", "ukraine": r"ukraine|ucrania|kyiv|kiev",
    "russia": r"russia|moscow|moscou|putin|kremlin", "china": r"china|beijing|pequim|xi jinping",
    "korea": r"korea|coreia|pyongyang|seoul|seul", "brazil": r"brazil|brasil|lula|brasilia",
    "iraq": r"iraq|iraque|baghdad|bagda", "gaza": r"gaza|hamas|palestin",
    "lebanon": r"lebanon|libano|beirut|beirute|hezbollah", "syria": r"syria|siria|damascus|damasco",
    "taiwan": r"taiwan", "venezuela": r"venezuela|maduro|caracas",
    "mexico": r"mexico|mexic", "argentina": r"argentina|milei|buenos aires",
}
ENTIDADES = {k: re.compile(v, re.I) for k, v in ENTIDADES.items()}


def entidades(texto):
    t = gj.sem_acento(texto)
    return {k for k, rx in ENTIDADES.items() if rx.search(t)}


def ler_feed_rapido(fonte):
    """Mesmo parsing do gerar_jornal, mas com timeout curto e só itens recentes."""
    bruto = gj.baixar(fonte["url"], t=TIMEOUT_FONTE)
    try:
        raiz = ET.fromstring(bruto)
    except ET.ParseError:
        limpo = re.sub(rb"[\x00-\x08\x0b\x0c\x0e-\x1f]", b" ", bruto)
        limpo = re.sub(rb'"(xmlns[:=])', rb'" \1', limpo)
        limpo = re.sub(rb"&(?!(?:amp|lt|gt|quot|apos|#\d+|#x[0-9a-fA-F]+);)", b"&amp;", limpo)
        raiz = ET.fromstring(limpo)
    limite = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=JANELA_HORAS)
    itens = []
    for el in raiz.iter():
        if gj.ln(el.tag) not in ("item", "entry"):
            continue
        d = {}
        for c in el:
            d.setdefault(gj.ln(c.tag), c)
        txt = lambda k: (d[k].text or "") if k in d else ""
        link = (d["link"].get("href") or d["link"].text or "").strip() if "link" in d else ""
        blob = txt("encoded") + txt("description") + txt("summary") + txt("content")
        quando = next((gj.data(txt(k)) for k in ("pubDate", "published", "updated", "date") if txt(k)), None)
        if not link or not quando or quando < limite:
            continue
        itens.append({"fonte": fonte["nome"], "titulo": gj.limpar(txt("title"), 200), "link": link,
                      "resumo": gj.limpar(blob, 400), "texto": gj.limpar(blob, 1200),
                      "imagem": gj.imagem_do_item(el, blob), "quando": quando,
                      "secao": fonte.get("secao", "World")})
    return itens


def coletar():
    fontes = [f for f in gj.CFG["fontes"] if f.get("url") and f.get("secao") in SECOES_TRIAGEM]
    itens, ok, falhas = [], 0, []
    with concurrent.futures.ThreadPoolExecutor(max_workers=12) as ex:
        futuros = {ex.submit(ler_feed_rapido, f): f["nome"] for f in fontes}
        for fut in concurrent.futures.as_completed(futuros, timeout=TIMEOUT_FONTE + 10):
            try:
                itens += fut.result()
                ok += 1
            except Exception as e:
                falhas.append(f"{futuros[fut]} ({type(e).__name__})")
    return itens, ok, falhas


def pontuar(it):
    texto = it["titulo"] + " " + it["resumo"][:200]
    return sum(p for p, rx in SINAIS if rx.search(texto))


def agrupar(itens):
    """Agrupa itens do mesmo fato por tokens significativos em comum (sem IA)."""
    cand = [i for i in itens if pontuar(i) >= 2]
    for i in cand:
        i["_tok"] = tokens(i["titulo"]) | entidades(i["titulo"] + " " + i["resumo"][:160])
        i["_pts"] = pontuar(i)
    grupos = []
    for it in sorted(cand, key=lambda x: -x["_pts"]):
        melhor, melhor_sim = None, 0
        for g in grupos:
            sim = len(it["_tok"] & g["tok"]) / max(1, min(len(it["_tok"]), len(g["tok"])))
            if sim > melhor_sim:
                melhor, melhor_sim = g, sim
        if melhor is not None and (melhor_sim >= 0.30 or len(it["_tok"] & melhor["tok"] & set(ENTIDADES)) >= 2):
            melhor["itens"].append(it)
            melhor["tok"] |= it["_tok"]
        else:
            grupos.append({"itens": [it], "tok": set(it["_tok"])})
    for g in grupos:
        g["fontes"] = {i["fonte"] for i in g["itens"]}
        g["pts"] = max(i["_pts"] for i in g["itens"]) + len(g["fontes"]) + min(3, len(g["itens"]) // 3)
    return sorted(grupos, key=lambda g: -g["pts"])


def eh_impacto(g):
    """Candidato forte: várias fontes no mesmo fato recente, com sinal grave."""
    return len(g["fontes"]) >= 3 and max(i["_pts"] for i in g["itens"]) >= 3


def relacionadas(grupo, todos, n=5):
    """As 5 da coluna da direita: mesmo fato primeiro; se faltar, o mais
    próximo do tema (tokens em comum), nunca notícia solta de outro assunto
    enquanto houver qualquer item do tema."""
    vistos, rel = set(), []
    for it in sorted(grupo["itens"], key=lambda x: x["quando"], reverse=True):
        if it["link"] not in vistos:
            vistos.add(it["link"]); rel.append(it)
    reais = min(len(rel), n)
    if len(rel) < n:
        resto = [i for i in todos if i["link"] not in vistos]
        resto.sort(key=lambda i: (len(tokens(i["titulo"]) & grupo["tok"]), i["quando"]), reverse=True)
        for it in resto:
            if len(rel) >= n:
                break
            if len(tokens(it["titulo"]) & grupo["tok"]) >= 1:
                rel.append(it); vistos.add(it["link"])
    return rel[:n], reais


def gemini_impacto(grupo, rel):
    """Uma chamada pequena: confirma impacto e escreve manchete + 5 relacionadas."""
    itens = grupo["itens"][:14]
    linhas = "\n".join(f'[{n}] ({i["fonte"]}) {i["titulo"]} :: {(i.get("texto") or i["resumo"])[:550]}'
                       for n, i in enumerate(itens))
    linhas_rel = "\n".join(f'[{n}] ({i["fonte"]}) {i["titulo"]} :: {i["resumo"][:160]}'
                           for n, i in enumerate(rel))
    pedido = f"""You are the editor-in-chief of an English-language newspaper. Several sources just reported what may be a major breaking event.
Decide if this is truly a high-impact event (attack, bombing, invasion, major disaster, assassination, declared war or similar) that deserves to become the main headline right now. Routine politics, sports, markets or speculation are NOT impact.
If it is impact, write in English, impartially (no loaded adjectives, no accusatory verbs, attribute claims, exact names/numbers, only facts below, invent nothing):
- "titulo": main headline, up to 90 characters
- "resumo": 3-4 sentences with the latest confirmed facts
- "detalhe": a LONG reading-page text of 300-450 words in 5-7 paragraphs separated by blank lines, built from ALL the event reports below: what happened, where and when, casualties and numbers (attributed to whoever reported them), retaliation or response, reactions from governments and institutions, and what is still unknown or unconfirmed. Only facts from the reports; invent nothing; where sources disagree, say so.
- "secao": exactly one of World, Brazil, Politics, Economy, Koreas
- "colunistas": opinion from this newspaper's two fixed columnists, based only on the facts above, right-leaning as the reader knows (skeptical of big government and regulation, pro free markets and fiscal discipline, strong national defense, American interests first, skeptical of international institutions), firm but sober, no insults or slogans. Each: a headline "titulo" up to 90 characters and "texto" of 120-180 words in 2-3 paragraphs. Marcus Hale writes the Washington column (U.S. government, White House, Congress, economy); Victor Kane writes World Conflicts (wars, deterrence, alliances). If the event is outside a columnist's beat, he comments on what it means for his beat.
- "relacionadas": for each of the 5 side stories below (same event/developments/reactions/context), an impartial English headline up to 90 characters, a 1-sentence summary, a reading-page text of 70-100 words and its own "secao", in the same order
Classify each side story by its SUBJECT and where the fact happens, never by the source: a Brazilian outlet reporting on a foreign conflict is World, not Brazil; Brazil only when the fact itself is about Brazil. An Iranian embassy story in Seoul is Koreas. Each "secao" is exactly one of World, Brazil, Politics, Economy, Koreas.
EVERYTHING must be in English, including the reading-page texts: translate any Portuguese source material, never copy it.
Reply ONLY with JSON: {{"impacto":true,"titulo":"...","resumo":"...","detalhe":"...","secao":"World","colunistas":[{{"nome":"Marcus Hale","editoria":"Washington","titulo":"...","texto":"..."}},{{"nome":"Victor Kane","editoria":"World Conflicts","titulo":"...","texto":"..."}}],"relacionadas":[{{"titulo":"...","resumo":"...","detalhe":"...","secao":"World"}}]}}
If it is NOT impact, reply ONLY: {{"impacto":false}}

EVENT REPORTS:
{linhas}

SIDE STORIES (related):
{linhas_rel}"""
    corpo = json.dumps({"contents": [{"parts": [{"text": pedido}]}],
                        "generationConfig": {"responseMimeType": "application/json",
                                             "temperature": 0.3}}).encode()
    for modelo in gj.MODELOS:
        req = urllib.request.Request(
            f"https://generativelanguage.googleapis.com/v1beta/models/{modelo}:generateContent",
            data=corpo, headers={"Content-Type": "application/json",
                                 "x-goog-api-key": os.environ["GEMINI_API_KEY"].strip()})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                saida = json.load(r)["candidates"][0]["content"]["parts"][0]["text"]
            print(f"Gemini: modelo {modelo}")
            return json.loads(re.sub(r"^```(?:json)?|```$", "", saida.strip()).strip())
        except Exception as e:
            print(f"[aviso] Gemini {modelo}: {e}")
    return {"impacto": False}


def parece_pt(texto):
    """Português de verdade, sem abortar por nome próprio (São Paulo, Rio de Janeiro)."""
    t = (texto or "").lower()
    hits = len(re.findall(r"\b(de|do|da|dos|das|em|para|com|que|uma|não|após|sobre|pelo|pela|"
                          r"foi|foram|segundo|disse|entre|também|ainda)\b", t))
    acentos = len(re.findall(r"[ãõçáéíóúâêôà]", t))
    return hits >= 3 or acentos >= 3 or (hits >= 1 and acentos >= 2)


def simular_gemini(grupo, rel):
    """Resposta simulada para teste local sem chave: monta o texto longo a
    partir dos resumos reais em inglês coletados e blocos de opinião
    marcados como simulação (em produção quem escreve é o Gemini)."""
    principal = max(grupo["itens"], key=lambda i: (bool(re.search(r"attack|strike|airstrike", i["titulo"], re.I)) and not gj.PT.search(i["titulo"]), i["_pts"]))
    frases, vistas = [], set()
    for i in grupo["itens"]:
        for f in re.split(r"(?<=[.!?])\s+", i.get("texto") or i["resumo"]):
            f = f.strip()
            chave = gj.sem_acento(f)[:60]
            if len(f) > 40 and chave not in vistas and not parece_pt(f):
                vistas.add(chave); frases.append(f)
    paras, atual = [], []
    for f in frases:
        atual.append(f)
        if len(" ".join(atual).split()) >= 70:
            paras.append(" ".join(atual)); atual = []
        if len(" ".join(paras).split()) >= 380:
            break
    if atual and len(paras) < 7:
        paras.append(" ".join(atual))
    opiniao = ("(Local simulation — in production Gemini writes this opinion from the "
               "confirmed facts.) The facts reported above are now the test: governments "
               "will be judged by what they do next, not by statements. Deterrence only "
               "works when adversaries believe there is a cost, and markets, allies and "
               "voters will all price in the response over the coming days. What matters "
               "is clarity of purpose, protection of American interests and no blank "
               "checks written in the heat of the moment.")
    return {"impacto": True, "simulado": True,
            "titulo": principal["titulo"][:90],
            "resumo": principal["resumo"][:420] or principal["titulo"],
            "detalhe": "\n\n".join(paras) or principal["titulo"],
            "secao": "Brazil" if "brazil" in entidades(principal["titulo"]) else "World",
            "colunistas": [
                {"nome": "Marcus Hale", "editoria": "Washington",
                 "titulo": "Washington will be judged by what follows", "texto": opiniao},
                {"nome": "Victor Kane", "editoria": "World Conflicts",
                 "titulo": "Deterrence is decided in the response", "texto": opiniao}],
            "relacionadas": [{"titulo": i["titulo"][:90], "resumo": i["resumo"][:220],
                              "detalhe": i["resumo"][:420],
                              "secao": ("Koreas" if "korea" in entidades(i["titulo"])
                                        else "Brazil" if "brazil" in entidades(i["titulo"])
                                        else "World")} for i in rel]}


COLUNISTAS_FIXOS = [("Marcus Hale", "Washington"), ("Victor Kane", "World Conflicts")]


def montar_editorial(resp):
    """Blocos de opinião dos colunistas p/ o leitor da manchete (campo 'e').
    Bloco curto ou em português é descartado; sem bloco válido, sai sem opinião."""
    blocos = []
    por_nome = {c.get("nome"): c for c in resp.get("colunistas", []) if isinstance(c, dict)}
    for nome, editoria in COLUNISTAS_FIXOS:
        c = por_nome.get(nome) or {}
        texto = (c.get("texto") or "").strip()
        if len(texto.split()) < 60 or parece_pt(texto):
            continue
        titulo = (c.get("titulo") or "").strip()
        blocos.append(f"{nome} — {editoria}" + (f"\n\n{titulo}" if titulo else "")
                      + f"\n\n{texto}")
    return "\n\n".join(blocos)


def hero_html(it, selo):
    faixa = ('<div style="background:#D7263D;color:#fff;font:800 clamp(1.4rem,3.4vw,2.4rem)/1.1 '
             'Inter,system-ui,sans-serif;letter-spacing:.04em;padding:14px 20px;border-radius:12px;'
             'margin:0 0 18px;display:flex;flex-wrap:wrap;gap:8px 18px;align-items:baseline">'
             '<span>● BREAKING NEWS</span>'
             f'<span style="font-size:.95rem;font-weight:700;opacity:.92">{gj.esc(selo)} (Brasília)</span></div>')
    return ('<div>' + faixa +
            f'<article class="ed-hero" style="--cor:{gj.cor(it["secao"])}" data-i="0">'
            f'<div class="im">{gj.foto(it)}</div>'
            f'<div class="k" style="margin-top:14px">{gj.esc(it["secao"])} · '
            f'<span style="color:#D7263D;font-weight:800">● {gj.esc(selo)}</span></div>'
            f'<h2><a class="h3a" href="{gj.esc(it["link"])}">{gj.esc(it["titulo"])}</a></h2>'
            f'<p>{gj.esc(it["resumo"])}</p>{gj.meta(it)}</article></div>')


def row_html(it, idx):
    sem = "" if it.get("imagem") else " sem"
    return (f'<article class="row{sem}" style="--cor:{gj.cor(it["secao"])}" data-i="{idx}">{gj.im(it)}'
            f'<div><div class="k">{gj.esc(it["secao"])}</div>'
            f'<h3><a class="h3a" href="{gj.esc(it["link"])}">{gj.esc(it["titulo"])}</a></h3>'
            f'{gj.meta(it)}</div></article>')


def aplicar(pagina_html, principal, rel, selo):
    """Troca SÓ a manchete principal e as 5 da coluna da direita da capa
    (HTML visível + dados do leitor). O resto da edição não é tocado."""
    agora = datetime.datetime.now(TZ)
    for it in [principal] + rel:
        it["hora"] = gj.ha(it.get("quando"), agora)
    novo_hero = hero_html(principal, selo)
    # Idempotência: remove TODAS as faixas BREAKING NEWS de rodadas
    # anteriores (senão cada rodada empilha uma faixa nova na capa).
    pagina_html = re.sub(r'<div style="background:#D7263D[^>]*>.*?</div>', '',
                         pagina_html, flags=re.S)
    # Troca o hero junto com os <div> invólucro das rodadas anteriores
    # (abertos antes do artigo e fechados logo depois dele, antes da
    # coluna da direita), para não acumular invólucros vazios.
    pagina_html, n = re.subn(
        r'(?:<div>)*<article class="ed-hero".*?</article>(?:</div>)*(?=<div class="ed-lado">)',
        lambda m: novo_hero, pagina_html, count=1, flags=re.S)
    if n != 1:
        raise RuntimeError("manchete principal (ed-hero) não encontrada na capa")
    inicio = pagina_html.find('<div class="ed-lado">')
    if inicio < 0:
        raise RuntimeError("coluna da direita (ed-lado) não encontrada na capa")
    trecho = pagina_html[inicio:]
    spans = [m.span() for m in re.finditer(r'<article class="row.*?</article>', trecho, re.S)][:len(rel)]
    if len(spans) < len(rel):
        raise RuntimeError("coluna da direita com menos itens que o esperado")
    for (a, b), idx, it in zip(reversed(spans), reversed(range(1, len(rel) + 1)), reversed(rel)):
        trecho = trecho[:a] + row_html(it, idx) + trecho[b:]
    pagina_html = pagina_html[:inicio] + trecho
    # dados do leitor interno: entradas 0..5
    m = re.search(r'(<script type="application/json" id="dados">)(.*?)(</script>)', pagina_html, re.S)
    if m:
        dados = json.loads(m.group(2))
        novos = [principal] + rel
        for idx, it in enumerate(novos):
            if idx < len(dados):
                dados[idx] = {"t": it["titulo"], "r": it["resumo"], "d": it.get("detalhe", ""),
                              "s": it["secao"], "c": gj.cor(it["secao"]), "f": it["fonte"],
                              "h": it.get("hora", ""), "l": it["link"],
                              "i": it.get("imagem", ""), "v": None,
                              "e": it.get("editorial", "")}
        dados_json = json.dumps(dados, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c")
        pagina_html = pagina_html[:m.start(2)] + dados_json + pagina_html[m.end(2):]
    if principal.get("editorial"):  # seção do leitor vira opinião dos colunistas
        pagina_html = pagina_html.replace("<h4>Editorial</h4>",
                                          "<h4>Opinion — our columnists</h4>", 1)
        pagina_html = pagina_html.replace(
            "Analysis written by AI from the facts in the source's feed. It reflects an "
            "editorial reading, not reporting. Read the original for the full story.",
            "Opinion written by AI columnists from the confirmed facts above, from a "
            "right-leaning perspective. It is analysis, not reporting; the headlines in "
            "this newspaper are written impartially.", 1)
    return pagina_html


def carregar_estado():
    try:
        return json.load(open(ESTADO, encoding="utf-8"))
    except Exception:
        return {}


def main():
    teste = "--teste" in sys.argv
    simular = "--simular" in sys.argv
    t0 = time.time()
    agora = datetime.datetime.now(TZ)
    estado = carregar_estado()
    hoje = f"{agora:%Y-%m-%d}"
    if estado.get("dia") != hoje:
        estado = {"dia": hoje, "chamadas_gemini": 0, "evento": estado.get("evento")}

    itens, fontes_ok, falhas = coletar()
    t_coleta = time.time() - t0
    grupos = agrupar(itens)
    t_triagem = time.time() - t0
    print(f"Coleta: {len(itens)} itens recentes de {fontes_ok} fontes "
          f"({t_coleta:.1f}s); falhas: {', '.join(falhas) or 'nenhuma'}")
    print(f"Triagem sem IA: {t_triagem - t_coleta:.2f}s; grupos candidatos: {len(grupos)}")
    for g in grupos[:5]:
        ex = max(g["itens"], key=lambda i: i["_pts"])
        print(f"  [{g['pts']} pts, {len(g['fontes'])} fontes, {len(g['itens'])} itens] {ex['titulo'][:110]}")

    fortes = [g for g in grupos if eh_impacto(g)]
    if not fortes:
        print("Sem notícia de impacto nesta rodada. Nada muda, nenhuma chamada ao Gemini.")
        print(f"Tempo total da rodada: {time.time() - t0:.1f}s | Chamadas Gemini hoje: {estado['chamadas_gemini']}")
        return
    grupo = fortes[0]
    rel, reais = relacionadas(grupo, itens, 5)
    print(f"Candidato forte: {len(grupo['fontes'])} fontes; relacionadas p/ coluna: "
          f"{len(rel)} ({reais} do mesmo fato, {len(rel) - reais} do tema)")

    # já estamos cobrindo este evento e não há fato novo? não chama o Gemini
    links = {i["link"] for i in grupo["itens"]}
    evento = estado.get("evento") or {}
    assinatura = hashlib.sha1(" ".join(sorted(grupo["tok"])[:12]).encode()).hexdigest()[:12]
    novos = links - set(evento.get("links", []))
    mesmo_evento = evento.get("assinatura") == assinatura or bool(links & set(evento.get("links", [])))
    if mesmo_evento and len(novos) < 2 and not simular:
        print("Mesmo evento já na manchete e sem fato novo relevante. Nada muda.")
        print(f"Tempo total da rodada: {time.time() - t0:.1f}s | Chamadas Gemini hoje: {estado['chamadas_gemini']}")
        return
    if estado["chamadas_gemini"] >= TETO_GEMINI_DIA and not simular:
        print(f"Teto diário de chamadas Gemini atingido ({TETO_GEMINI_DIA}). Nada muda.")
        return

    t_g0 = time.time()
    resp = simular_gemini(grupo, rel) if simular else gemini_impacto(grupo, rel)
    t_gemini = time.time() - t_g0
    if not simular:
        estado["chamadas_gemini"] += 1
    print(f"Gemini: {t_gemini:.1f}s | chamadas hoje: {estado['chamadas_gemini']}/{TETO_GEMINI_DIA}")
    if not resp.get("impacto"):
        print("Gemini não confirmou impacto. Nada muda.")
        json.dump(estado, open(ESTADO, "w", encoding="utf-8"), ensure_ascii=False)
        return

    # seção do FATO (ex.: World p/ conflito internacional), nunca a da fonte;
    # corpo de leitura só do Gemini, em inglês — nunca o texto cru da fonte
    secao_fato = gj.canonica(resp.get("secao") or "World")
    if secao_fato not in SECOES_TRIAGEM:
        secao_fato = "World"
    principal_base = max(grupo["itens"], key=lambda i: (bool(i.get("imagem")), i["_pts"]))
    principal = dict(principal_base, titulo=resp["titulo"], resumo=resp["resumo"],
                     detalhe=resp.get("detalhe", ""), secao=secao_fato,
                     editorial=montar_editorial(resp))
    for it, r in zip(rel, resp.get("relacionadas", [])):
        it["titulo"], it["resumo"] = r.get("titulo", ""), r.get("resumo", "")
        it["detalhe"] = r.get("detalhe", "")
        # seção pelo ASSUNTO de cada relacionada, nunca pela fonte
        # (CNN Brasil sobre conflito estrangeiro = World; embaixada em Seul = Koreas)
        secao_rel = gj.canonica(r.get("secao") or "")
        it["secao"] = secao_rel if secao_rel in SECOES_TRIAGEM else secao_fato
    for it in [principal] + rel:  # corpo em português ou vazio: usa o resumo em inglês
        if not it.get("detalhe") or parece_pt(it["detalhe"]):
            it["detalhe"] = it["resumo"]
    if not simular and any(parece_pt(it["titulo"]) or parece_pt(it["resumo"])
                           for it in [principal] + rel):
        print("Gemini devolveu título/resumo em português. Não publica; fica a capa atual.")
        json.dump(estado, open(ESTADO, "w", encoding="utf-8"), ensure_ascii=False)
        return
    selo = f"Updated {agora:%H:%M}"
    origem = os.path.join(RAIZ, "docs", "index.html")
    pagina_html = open(origem, encoding="utf-8").read()
    pagina_html = aplicar(pagina_html, principal, rel, selo)
    destino = os.path.join(RAIZ, "docs", "impacto-teste.html" if teste or simular else "index.html")
    open(destino, "w", encoding="utf-8").write(pagina_html)

    novo_evento = not mesmo_evento
    estado["evento"] = {"assinatura": assinatura, "titulo": principal["titulo"],
                        "atualizado": agora.isoformat(), "links": sorted(links)[:60]}
    if not (teste or simular):
        json.dump(estado, open(ESTADO, "w", encoding="utf-8"), ensure_ascii=False)
        # noticias.json: só as 6 primeiras entradas
        caminho_n = os.path.join(RAIZ, "docs", "noticias.json")
        dados_n = json.load(open(caminho_n, encoding="utf-8"))
        for idx, it in enumerate([principal] + rel):
            if idx < len(dados_n.get("itens", [])):
                dados_n["itens"][idx] = {"t": it["titulo"], "r": it["resumo"],
                                         "d": it.get("detalhe", ""),
                                         "e": it.get("editorial", ""),
                                         "s": it["secao"], "f": it["fonte"]}
        json.dump(dados_n, open(caminho_n, "w", encoding="utf-8"), ensure_ascii=False)
        if novo_evento:  # o workflow avisa no Telegram só em impacto NOVO
            open(os.path.join(RAIZ, ".impacto-novo"), "w").write(principal["titulo"])
    print(f"Manchete de impacto aplicada ({'teste' if teste or simular else 'produção'}): {principal['titulo']}")
    print(f"Texto principal: {len(principal['detalhe'].split())} palavras; "
          f"opinião dos colunistas: {len(principal['editorial'].split())} palavras "
          f"({'Marcus Hale' in principal['editorial']}, {'Victor Kane' in principal['editorial']})")
    print(f"Coluna da direita: {len(rel)} relacionadas ({reais} do mesmo fato). Selo: {selo}")
    print(f"Tempo total da rodada: {time.time() - t0:.1f}s "
          f"(coleta {t_coleta:.1f}s + triagem {t_triagem - t_coleta:.2f}s + Gemini {t_gemini:.1f}s)")


if __name__ == "__main__":
    main()
