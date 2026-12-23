"""Testes da MONTAGEM das versões (gancho + corpo + CTA) e das tentativas repetidas.
Caso real de 11/12 (vídeo IMG 0008, óculos Saint Germain, 179 s, gravado com 3 tentativas de gancho e 3 de CTA):
- a 3ª tentativa do gancho ("Tá tão barato que tem gente duvidando...") ficava no meio de todas as versões
  (dois inícios de frase iguais);
- a regra de gagueira apagava "que você vai cair para trás na hora" e deixava "que você olhar aqui no carrinho
  laranja" solto logo depois do gancho;
- a 1ª tentativa da CTA ("Então eu vou tentar deixar no carrinho laranja...") ficava no meio do vídeo.
Roda sem Modal e sem vídeo: python testes/rodar_todos.py"""
import os as _os, sys as _sys
if not _sys.flags.utf8_mode:          # Windows: força UTF-8 (acentos da transcrição e do plano)
    import subprocess as _sp
    raise SystemExit(_sp.call([_sys.executable, "-X", "utf8"] + _sys.argv))

import json, pathlib, sys
from unittest import mock

AQUI = pathlib.Path(__file__).resolve().parent
PACOTE = AQUI.parent
sys.modules.setdefault("modal", mock.MagicMock())
sys.path[:0] = [str(PACOTE / "editor"), str(PACOTE)]
import editor as ed            # noqa: E402
import modal_app as M          # noqa: E402

falhas = []
def confere(nome, ok):
    print(("ok   " if ok else "FALHOU ") + nome)
    if not ok:
        falhas.append(nome)


def plano_de(tr, duracao):
    """O mesmo plano de cortes do editor (editor.plan), sem precisar do vídeo."""
    import os, shutil, tempfile
    pasta = tempfile.mkdtemp()
    try:
        video = os.path.join(pasta, "bruto.mov")
        json.dump(tr, open(ed.paths(video)[0], "w"))
        with mock.patch.object(ed, "duration", lambda v: duracao), mock.patch.object(ed, "detect_capa", lambda v: None), \
                mock.patch.object(ed, "detectar_surpresas", lambda v, f: []):
            ed.plan(video)
        return json.load(open(ed.paths(video)[1]))
    finally:
        shutil.rmtree(pasta, ignore_errors=True)


def texto(tr):
    return " ".join(t["texto"] for t in tr)


def dur(tr):
    return sum(t["e"] - t["s"] for t in tr)


def conta(tr, trecho):
    return texto(tr).lower().count(trecho.lower())


# ================================================================= caso real IMG 0008 (11/12)
TR = json.load(open(AQUI / "casos" / "img0008_transcricao.json", encoding="utf-8"))
DUR = 179.375
manter, removidos = ed.limpar_tentativas(TR["palavras"], voz=TR.get("trechos_voz"))
fica = " ".join(w["w"] for w, m in zip(TR["palavras"], manter) if m)
confere("frase normal com 'que você' duas vezes NÃO é gagueira ('cair para trás na hora que você olhar')",
        "cair para trás na hora que você olhar" in fica)
confere("enumeração 'com qualquer personalidade, com qualquer look' fica inteira",
        "com qualquer personalidade, com qualquer look" in fica)
confere("tentativa cortada 'O que eu gosto é ele com...' sai (fica a refeita)",
        "ele com..." not in fica and "O que eu gosto é que ele consegue" in fica)

PLANO = plano_de(TR, DUR)
_, _, FRASES = ed.limpar(TR)
h, c, fonte = M._detectar_hooks_ctas(FRASES, DUR) if not M.os.environ.get("ANTHROPIC_API_KEY") else (None, None, None)
if h is not None:
    confere(f"IMG 0008: 2 ganchos = 'Me desculpa...' e a ÚLTIMA tentativa de 'Tá tão barato...' "
            f"(achou: {' | '.join(x['texto'][:30] for x in h)})",
            len(h) == 2 and h[0]["texto"].startswith("Me desculpa") and "tem gente duvidando" in h[1]["texto"])
    confere("IMG 0008: gancho 'Me desculpa...' vai até o fim da frase (não corta em 'num preço')",
            h[0]["texto"].rstrip(".").endswith("carrinho laranja"))
    confere(f"IMG 0008: 2 CTAs no fim (achou {len(c)})", len(c) == 2 and all(x["s"] > 140 for x in c))


def confere_versoes(nome, combos, hooks, ctas):
    confere(f"{nome}: gerou versões ({len(combos)})", len(combos) >= 4)
    for rot, hi, ci, tr in combos:
        hk, ct = hooks[hi], ctas[ci]
        ini = tr[0]["texto"].lower()
        confere(f"{nome} [{rot}]: abre com o gancho dela", hk["texto"].lower()[:25] in texto(tr[:2]).lower())
        confere(f"{nome} [{rot}]: nunca abre com chamada de compra",
                not M._RE_CTA_FORTE.search(ini.split(".")[0]) or ini.startswith("me desculpa"))
        confere(f"{nome} [{rot}]: termina com a CTA dela", ct["texto"].lower()[:25] in texto(tr[-2:]).lower())
        sobre = lambda t, x: min(t["e"], x["e"]) - max(t["s"], x["s"]) > 0.5
        confere(f"{nome} [{rot}]: o gancho é falado 1 vez só (pelo tempo: nenhum outro pedaço repete a fala dele)",
                not any(sobre(t, hk) for t in tr[len([1 for t in tr[:3] if sobre(t, hk)]):]))
        n_barato = conta(tr, "tá tão barato")
        confere(f"{nome} [{rot}]: 'Tá tão barato...' no máximo 1x fora do gancho do meio ({n_barato})",
                n_barato <= 1)
        confere(f"{nome} [{rot}]: só 1 CTA ('não trabalha com muito estoque' = {conta(tr, 'não trabalha com muito estoque')})",
                conta(tr, "não trabalha com muito estoque") == 1)
        confere(f"{nome} [{rot}]: sem pedaço solto 'que você olhar' depois do gancho",
                not any(t["texto"].lower().startswith("que você olhar") for t in tr))
        confere(f"{nome} [{rot}]: 'sorte sua' (1ª tentativa da CTA) não entra", conta(tr, "sorte sua") == 0)
        confere(f"{nome} [{rot}]: a apresentação inteira está lá",
                all(conta(tr, x) == 1 for x in ("case de couro", "proteção contra raios", "modelo coringa",
                                                "ainda assim ficou perfeito")))
        confere(f"{nome} [{rot}]: sem 'então...' solto emendando na CTA", "look, então" not in texto(tr)
                and not any(t["texto"].rstrip().lower().endswith(("então...", "então…")) for t in tr))
        tempos = [t["s"] for t in tr if not sobre(t, hk) and not sobre(t, ct)]
        confere(f"{nome} [{rot}]: corpo em ordem", tempos == sorted(tempos))


combos, hooks, ctas = M._combinacoes(PLANO, FRASES, {"automatico": True, "modo": "todas"}, DUR)
confere_versoes("IMG 0008 automático", combos, hooks, ctas)
combos, hooks, ctas = M._combinacoes(PLANO, FRASES, {"automatico": True, "modo": "todas"}, DUR, meio=3)
confere_versoes("IMG 0008 automático + ganchos do meio", combos, hooks, ctas)

# ganchos do meio escolhidos pela IA (como em 09/12): simula a IA marcando TODAS as falas que ela recebe, inclusive
# chamadas de compra. Ela só pode receber o corpo (sem as tentativas de gancho/CTA) e CTA nunca vira gancho do meio.
recebeu = []
def ia_falsa(corpo, n, produto=""):
    recebeu.extend(corpo)
    return [{"s": f["s"], "e": f["e"], "texto": f["texto"], "motivos": ["IA"]} for f in corpo[:n + 1]] + \
           [{"s": 128.86, "e": 134.72, "texto": TR["frases"][13]["texto"], "motivos": ["IA"]}]
with mock.patch.dict(M.os.environ, {"ANTHROPIC_API_KEY": "teste"}), \
        mock.patch.object(M, "_ganchos_do_meio_ia", ia_falsa), \
        mock.patch.object(M, "_detectar_bruto", lambda fr, d: M._heuristica_hooks_ctas(fr, d) + ("pausas",)):
    combos, hooks, ctas = M._combinacoes(PLANO, FRASES, {"automatico": True, "modo": "todas"}, DUR, meio=3)
meio = [x for x in hooks if x.get("meio")]
confere(f"IA do meio só recebe o corpo (de {min(f['s'] for f in recebeu):.0f}s a {max(f['e'] for f in recebeu):.0f}s)",
        recebeu and min(f["s"] for f in recebeu) > 50 and max(f["e"] for f in recebeu) < 128)
confere(f"IMG 0008: {len(meio)} ganchos do meio, nenhum é tentativa de gancho nem CTA "
        f"({' | '.join(x['texto'][:30] for x in meio)})",
        len(meio) >= 2 and all("barato" not in x["texto"].lower() and "carrinho" not in x["texto"].lower() for x in meio))
confere("gancho do meio nunca é continuação da frase anterior ('...e agora a' + 'minha última comprinha')",
        all(not x["texto"].lower().startswith("minha última") for x in meio))
confere_versoes("IMG 0008 com ganchos do meio da IA", combos, hooks, ctas)
confere(f"IMG 0008: 2 ganchos x 2 CTAs + 1 versão por gancho do meio ({len(combos)} versões)",
        len(combos) == 2 * 2 + len(meio))

# opção "tem mais ganchos e CTAs / identificar sozinho" DESMARCADA (relato da Natana 23/12): 1 vídeo só, mas as
# tentativas repetidas do gancho e da CTA não podem ficar todas no vídeo; fica a última de cada
for meio_ in (0, 3):
    combos, hooks, ctas = M._combinacoes(PLANO, FRASES, {"automatico": False, "hooks": [], "ctas": []}, DUR, meio=meio_)
    normais = [cb for cb in combos if not (cb[1] is not None and hooks[cb[1]].get("meio"))]
    confere(f"IMG 0008 opção desmarcada (meio={meio_}): 1 vídeo normal ({len(normais)})", len(normais) == 1)
    for rot, hi, ci, tr in combos:
        r = f"IMG 0008 opção desmarcada (meio={meio_}) [{rot or 'única'}]"
        confere(f"{r}: 'Tá tão barato' 1x ({conta(tr, 'tá tão barato')})", conta(tr, "tá tão barato") == 1)
        confere(f"{r}: CTA 1x ('não trabalha com muito estoque' = {conta(tr, 'não trabalha com muito estoque')})",
                conta(tr, "não trabalha com muito estoque") == 1)
        confere(f"{r}: 'sorte sua' (tentativa da CTA) não entra", conta(tr, "sorte sua") == 0)
        confere(f"{r}: fica a ÚLTIMA CTA ('Como eu sei que...')", "chega bem rapidinho" in texto(tr[-2:]).lower())
        confere(f"{r}: a apresentação inteira está lá",
                all(conta(tr, x) == 1 for x in ("case de couro", "proteção contra raios", "modelo coringa",
                                                "ainda assim ficou perfeito", "última comprinha")))

# IMG 4954 com a opção desmarcada: ela gravou 5 aberturas DIFERENTES e 5 chamadas DIFERENTES (nenhuma repete a
# ideia de outra). Desmarcada = "não invente versões": sai o vídeo dela inteiro, na ordem, sem cortar fala boa
TR4 = json.load(open(AQUI / "casos" / "img4954_transcricao.json", encoding="utf-8"))
DUR4 = 233.0
PLANO4 = plano_de(TR4, DUR4)
_, _, FRASES4 = ed.limpar(TR4)
_h4 = [(2.4, 10.83), (25.28, 33.08), (38.11, 43.52), (53.33, 63.28), (67.21, 74.16)]
_c4 = [(165.67, 173.08), (177.48, 186.43), (191.34, 201.05), (204.72, 220.75), (221.99, 231.92)]
def _ach(lista):
    return [{"s": a, "e": b, "texto": " ".join(f["texto"] for f in FRASES4 if f["s"] >= a - 0.2 and f["e"] <= b + 0.2)}
            for a, b in lista]
with mock.patch.object(M, "_detectar_hooks_ctas", lambda fr, d: (_ach(_h4), _ach(_c4), "ia")):
    combos, hooks, ctas = M._combinacoes(PLANO4, FRASES4, {"automatico": False, "hooks": [], "ctas": []}, DUR4, meio=0)
tr = combos[0][3]
confere(f"IMG 4954 opção desmarcada: 1 vídeo ({len(combos)})", len(combos) == 1)
confere(f"IMG 4954 opção desmarcada (5 aberturas e 5 chamadas = várias versões gravadas): 1 abertura e 1 chamada, "
        f"a última de cada ({dur(tr):.0f}s)",
        conta(tr, "espumando pela boca") == 1 and conta(tr, "que loucura é essa") == 0 and conta(tr, "nem questiona") == 1
        and conta(tr, "chegou muito rápido") == 0 and 50 < dur(tr) < 90)
confere("IMG 4954 opção desmarcada: a apresentação inteira está lá",
        all(conta(tr, x) >= 1 for x in ("detalhes no prateado", "vive esgotado", "case para você proteger")))
confere("IMG 4954 opção desmarcada: nenhum pedaço do bruto toca 2 vezes",
        all(min(a["e"], b["e"]) - max(a["s"], b["s"]) <= 0.01 for n_, a in enumerate(tr) for b in tr[n_ + 1:]))

# as listas que ficaram gravadas nas 10 versões de 09/12 (com os tempos antigos): refazer qualquer uma já sai certo
ANTIGAS = {"automatico": False, "modo": "todas",
           "hooks": [{"s": 5.528, "e": 10.588, "texto": TR["frases"][0]["texto"]},
                     {"s": 23.543, "e": 31.583, "texto": "Me desculpa quem comprou antes, mas agora esse que é um dos "
                                                          "modelinhos mais vendidos de óculos da Saint -Germain acabou de entrar num preço"},
                     {"s": 43.7, "e": 48.58, "meio": True, "texto": TR["frases"][2]["texto"]},
                     {"s": 59.198, "e": 63.609, "meio": True, "texto": TR["frases"][4]["texto"]},
                     {"s": 96.462, "e": 104.862, "meio": True, "texto": TR["frases"][10]["texto"]}],
           "ctas": [{"s": 150.055, "e": 156.835, "texto": TR["frases"][15]["texto"]},
                    {"s": 164.169, "e": 176.889, "texto": TR["frases"][16]["texto"] + " " + TR["frases"][17]["texto"]}]}
combos, hooks, ctas = M._combinacoes(PLANO, FRASES, ANTIGAS, DUR)
confere(f"versões antigas: 2 ganchos x 2 CTAs + 3 do meio = 7 ({len(combos)})", len(combos) == 7)
# refazer cada uma das 10 versões que já existem (cada gancho do meio com cada CTA): sai a combinação DELA
refeitas = []
for hi_ in range(5):
    for ci_ in range(2):
        cb, hooks, ctas = M._combinacoes(PLANO, FRASES, ANTIGAS, DUR, alvo=(hi_, ci_))
        confere(f"refazer versão antiga gancho {hi_ + 1} + CTA {ci_ + 1}: sai exatamente ela",
                len(cb) == 1 and cb[0][1] == hi_ and cb[0][2] == ci_)
        refeitas += cb
for rot, hi, ci, tr in refeitas:
    confere(f"versões antigas [{rot}]: sem 'sorte sua' e com 1 CTA só",
            conta(tr, "sorte sua") == 0 and conta(tr, "não trabalha com muito estoque") == 1)
    confere(f"versões antigas [{rot}]: gancho 'Me desculpa' inteiro, sem pedaço solto",
            not any(t["texto"].lower().startswith("que você olhar") for t in tr)
            and (not hooks[hi]["texto"].startswith("Me desculpa") or "carrinho laranja" in texto(tr[:2])))
    if not hooks[hi].get("meio"):
        confere(f"versões antigas [{rot}]: nenhum outro 'Tá tão barato' no corpo", conta(tr, "tá tão barato") <= 1)

# ================================================================= resposta da IA com bloco de raciocínio (11/12)
class _B:
    def __init__(self, tipo, **kw):
        self.type = tipo; self.__dict__.update(kw)
resp = mock.Mock(content=[_B("thinking", thinking="..."), _B("text", text='{"hooks": [[0, 0]], "ctas": []}')])
confere("lê o texto da IA mesmo quando vem um bloco de raciocínio antes", M._texto_ia(resp) == '{"hooks": [[0, 0]], "ctas": []}')
confere("nenhuma chamada da IA lê content[0].text", "content[0].text" not in (PACOTE / "modal_app.py").read_text(encoding="utf-8"))

# ================================================================= casos genéricos (o mesmo erro em outro vídeo)
def palavras(falas):
    ws, t = [], 0.5
    for pausa, txt in falas:
        t += pausa
        for w in txt.split():
            ws.append({"s": round(t, 3), "e": round(t + 0.3, 3), "w": w, "p": 0.95}); t += 0.35
    return ws


def montar(falas, comb=None, meio=0):
    tr = {"versao": 3, "palavras": palavras(falas)}
    dur = tr["palavras"][-1]["e"] + 1.0
    plano = plano_de(tr, dur)
    _, _, fr = ed.limpar(tr)
    return M._combinacoes(plano, fr, comb or {"automatico": True, "modo": "todas"}, dur, meio=meio)


# IMG 0012 (ensaio de 23/12): o detector partiu a CTA em 2 pedaços colados; com a opção desmarcada, ficar só com o
# último apagava "Essa cor aqui que eu escolhi... Tem várias amigas relatando..." (fala boa)
F12 = [(0, "Dessa vez, quem esperou se deu melhor, porque esse óculos está no melhor preço aqui no carrinho laranja."),
       (1.0, "Eu sou fã da marca, eles entregam muita qualidade por um precinho muito justo."),
       (0.8, "Esse modelo é o modelo coringa, combina muito bem com qualquer formato de rosto."),
       (0.9, "Amo os detalhes, ele é bem delicado e bem leve também."),
       (2.0, "Essa cor aqui que eu escolhi é a cor chá, então vou deixar no carrinho laranja pra você escolher a sua cor favorita."),
       (0.3, "Tem várias amigas relatando que levaram mais de uma cor porque tá valendo muito a pena."),
       (2.2, "Já garante o seu antes que a sua cor favorita esgote.")]
TR12 = {"versao": 3, "palavras": palavras(F12)}
DUR12 = TR12["palavras"][-1]["e"] + 1.0
PLANO12 = plano_de(TR12, DUR12)
_, _, FR12 = ed.limpar(TR12)
_pega = lambda ini: [f for f in FR12 if f["texto"].startswith(ini)][0]
_cta_a, _cta_b, _cta_c = _pega("Essa cor"), _pega("Tem várias"), _pega("Já garante")
with mock.patch.object(M, "_detectar_hooks_ctas", lambda fr, d: (
        [dict(FR12[0])], [{"s": _cta_a["s"], "e": _cta_b["e"], "texto": _cta_a["texto"] + " " + _cta_b["texto"]}, dict(_cta_c)], "ia")):
    combos, hooks, ctas = M._combinacoes(PLANO12, FR12, {"automatico": False, "hooks": [], "ctas": []}, DUR12, meio=0)
tr = combos[0][3]
confere(f"IMG 0012 opção desmarcada: CTA partida em 2 pedaços fica INTEIRA ({texto(tr)[-160:]})",
        len(combos) == 1 and conta(tr, "essa cor aqui") == 1 and conta(tr, "várias amigas") == 1 and conta(tr, "já garante") == 1)

# IMG 0012 de verdade (transcrição do bruto, ensaio de 23/12): a IA marcou só "Já garante o seu antes que a sua cor
# favorita esgote." como CTA, e a zona de CTAs engolia a fala boa colada antes dela, em TODAS as versões
TR12r = json.load(open(AQUI / "casos" / "img0012_transcricao.json", encoding="utf-8"))
DUR12r = 80.5
PLANO12r = plano_de(TR12r, DUR12r)
_, _, FR12r = ed.limpar(TR12r)
_h12 = [dict(f) for f in FR12r if f["texto"].startswith("Dessa vez")]
_c12 = [dict(f) for f in FR12r if f["texto"].startswith("Já garante o seu")]
for comb in ({"automatico": True}, {"automatico": False, "hooks": [], "ctas": []}):
    with mock.patch.object(M, "_detectar_hooks_ctas", lambda fr, d: ([dict(x) for x in _h12], [dict(x) for x in _c12], "ia")):
        combos, hooks, ctas = M._combinacoes(PLANO12r, FR12r, comb, DUR12r, meio=0)
    for rot, hi, ci, tr in combos:
        f = " ".join(w["w"] for t in tr for w in TR12r["palavras"] if t["s"] <= (w["s"] + w["e"]) / 2 < t["e"]).lower()
        r = f"IMG 0012 real ({'marcada' if comb['automatico'] else 'desmarcada'}) [{rot or 'única'}]"
        confere(f"{r}: fala da cor chá e das amigas fica no vídeo", "essa cor aqui que eu escolhi" in f and "várias amigas" in f)
        confere(f"{r}: 'Já garante' 1x só (a tentativa 'Já garante seu antes que só...' sai)", f.count("já garante") == 1)
        confere(f"{r}: termina com a CTA", f.endswith("cor favorita esgote."))

# IMG 0007 de verdade (ensaio de 23/12), opção desmarcada: a abertura "Falso e falso. Muito cuidado..." e a chamada
# "Mas como o preço... Então aproveita... Aliás, eu vou tentar deixar, Se estiver aparecendo não dá bobeira..." (ela
# só refez o FIM da chamada) ficam inteiras; as tentativas do fim saem (o editor já tira)
TR7 = json.load(open(AQUI / "casos" / "img0007_real.json", encoding="utf-8"))
DUR7 = 121.0
PLANO7 = plano_de(TR7, DUR7)
_, _, FR7 = ed.limpar(TR7)
def _ach7(ini, fim):
    fs = [f for f in FR7 if f["s"] >= ini - 0.1 and f["e"] <= fim + 0.1]
    return {"s": fs[0]["s"], "e": fs[-1]["e"], "texto": " ".join(f["texto"] for f in fs)}
_h7 = [_ach7(2.2, 7.4), _ach7(19.7, 30.8)]
_c7 = [_ach7(90.8, 93.5), _ach7(113.9, 119.9)]
for meio_ in (0, 3):
    with mock.patch.object(M, "_detectar_hooks_ctas", lambda fr, d: ([dict(x) for x in _h7], [dict(x) for x in _c7], "ia")):
        combos, hooks, ctas = M._combinacoes(PLANO7, FR7, {"automatico": False, "hooks": [], "ctas": []}, DUR7, meio=meio_)
    for rot, hi, ci, tr in combos:
        f = " ".join(w["w"] for t in tr for w in TR7["palavras"] if t["s"] <= (w["s"] + w["e"]) / 2 < t["e"]).lower()
        r = f"IMG 0007 real desmarcada meio={meio_} [{rot or 'única'}]"
        if not (hi is not None and hooks[hi].get("meio")):
            confere(f"{r}: abre com 'Falso e falso. Muito cuidado...'", f.startswith("falso e falso. muito cuidado"))
        confere(f"{r}: chamada inteira ('vive esgotando. Então aproveita... Aliás, eu vou tentar deixar, se estiver aparecendo não dá bobeira')",
                "vive esgotando. então aproveita" in f and "tentar deixar, se estiver aparecendo não dá bobeira" in f)
        confere(f"{r}: 'se estiver aparecendo' 1x e 'tá tão barato' 1x", f.count("se estiver aparecendo") == 1 and f.count("tá tão barato") == 1)
    if meio_:
        confere(f"IMG 0007 real desmarcada meio=3: versões com gancho do meio ({len(combos)})", len(combos) >= 2)
        for rot, hi, ci, tr in combos[1:]:
            f = " ".join(w["w"] for t in tr for w in TR7["palavras"] if t["s"] <= (w["s"] + w["e"]) / 2 < t["e"]).lower()
            confere(f"IMG 0007 [{rot}]: o gancho do meio abre no lugar da abertura (sem 'Falso e falso' / 'Eu tenho várias')",
                    "falso e falso" not in f and "eu tenho várias" not in f and "apresentação" not in f)
        # refazer uma versão do meio (as filhas guardam o corte): sai a mesma
        fixas = {"automatico": False, "modo": "todas", "unico": True, "tirar": hooks[0].get("tirar"), "abertura": hooks[0].get("abertura"),
                 "hooks": [{"s": x["s"], "e": x["e"], "texto": x["texto"], **({"meio": True} if x.get("meio") else {})} for x in hooks],
                 "ctas": [{"s": x["s"], "e": x["e"], "texto": x["texto"]} for x in ctas]}
        for rot, hi, ci, tr in combos:
            cb, _h, _c = M._combinacoes(PLANO7, FR7, fixas, DUR7, alvo=(hi, ci))
            confere(f"IMG 0007 refazer [{rot}]: sai a mesma versão", len(cb) == 1 and cb[0][3] == tr)

GANCHOS = [(0, "Gente, esse sérum deixou minha pele lisinha em uma semana."),
           (6.0, "Você não vai acreditar no que esse sérum fez com a minha pele."),
           (6.0, "Gente, esse sérum deixou a minha pele lisinha e iluminada em sete dias.")]   # refez o 1º
CORPO = [(5.0, "Ele vem nesse frasco com conta-gotas."), (0.6, "A textura é bem leve e absorve rápido."),
         (0.8, "Eu passo de manhã e de noite antes do hidratante."), (1.5, "Tem vitamina C e ácido hialurônico."),
         (0.9, "Em poucos dias as manchinhas já clarearam."), (1.0, "E o cheirinho é muito suave.")]
CTAS = [(5.0, "Então eu vou deixar no carrinho laranja porque esse sérum esgota rápido."),          # 1ª tentativa
        (1.5, "Se ainda aparecer, sorte sua."),
        (5.0, "Corre no carrinho laranja e garante o seu antes que acabe."),
        (5.0, "Como esse sérum esgota rápido, eu vou deixar no carrinho laranja pra você garantir o seu.")]
combos, hooks, ctas = montar(GANCHOS + CORPO + CTAS)
confere(f"genérico: gancho refeito -> fica só a última tentativa ({len(hooks)} ganchos)",
        len(hooks) == 2 and not any("uma semana" in x["texto"] for x in hooks))
for rot, hi, ci, tr in combos:
    confere(f"genérico [{rot}]: abre com gancho, fecha com CTA, nada repetido no corpo",
            tr[0]["texto"].lower()[:15] == hooks[hi]["texto"].lower()[:15]
            and conta(tr, "carrinho laranja") == 1 and conta(tr, "sorte sua") == 0
            and conta(tr, "deixou minha pele lisinha em uma semana") == 0
            and texto(tr[-2:]).lower().find(ctas[ci]["texto"].lower()[:20]) >= 0)

# CTA dita no fim de um gancho do começo continua no gancho (não é empurrada para o fim nem cortada)
G2 = [(0, "Olha o preço desse relógio no carrinho laranja, gente."), (6.0, "Quem pagou caro nesse relógio vai chorar.")]
C2 = [(5.0, "Garante o seu no carrinho laranja."), (5.0, "Corre no link e aproveita esse precinho.")]
combos, hooks, ctas = montar(G2 + CORPO + C2)
confere(f"gancho com 'carrinho laranja' no COMEÇO continua sendo gancho ({len(hooks)} ganchos, {len(ctas)} CTAs)",
        len(hooks) == 2 and len(ctas) == 2)
confere("e cada versão abre com o seu gancho", all(tr[0]["texto"].lower()[:12] == hooks[hi]["texto"].lower()[:12]
                                                  for _, hi, _, tr in combos))

# vídeo simples (1 gancho, 1 CTA, nenhuma tentativa): continua igual ao plano de cortes, sem mexer em nada
simples = [(0, "Gente, olha esse sérum.")] + CORPO + [(5.0, "Garante o seu no carrinho laranja.")]
tr_s = {"versao": 3, "palavras": palavras(simples)}
dur_s = tr_s["palavras"][-1]["e"] + 1.0
pl = plano_de(tr_s, dur_s)
_, _, fr_s = ed.limpar(tr_s)
combos, _, _ = M._combinacoes(pl, fr_s, {"automatico": True}, dur_s)
confere("vídeo simples: 1 versão idêntica ao plano de cortes", len(combos) == 1 and combos[0][3] == pl["trechos"])

# vídeo simples mas com a CTA gravada 2x: só a última fica (antes a 1ª ficava no meio)
dupla = [(0, "Gente, olha esse sérum.")] + CORPO + [(5.0, "Então eu vou deixar no carrinho laranja pra você."),
                                                   (5.0, "Eu vou deixar no carrinho laranja pra você garantir o seu.")]
combos, hooks, ctas = montar(dupla)
confere(f"CTA gravada 2x: 'carrinho laranja' aparece 1x em cada versão ({[conta(tr, 'carrinho laranja') for *_, tr in combos]})",
        all(conta(tr, "carrinho laranja") == 1 and texto(tr).rstrip(".").endswith("garantir o seu") for *_, tr in combos))

# ================================================================= caso real IMG 0148 (relato de 18/12)
# Óculos Ryu, 90 s. Ela errou e recomeçou 4 vezes: "um dos formatos mais vendidos, esse aqui é um dos modelinhos
# mais vendidos", "Cat Eye, traz" [3 s] "Traz uma elegância", "isso porque o..." "Isso porque a lente" (o que ficou
# no vídeo dela) e "logo pode esgotar, logo pode esgotar todas as cores". Confere PALAVRA POR PALAVRA, pelo tempo,
# o que cada versão fala, montando as versões como a produção montou (ganchos/CTA/gancho do meio de 12/12).
TR2 = json.load(open(AQUI / "casos" / "img0148_transcricao.json", encoding="utf-8"))
DUR2 = 90.1217
PLANO2 = plano_de(TR2, DUR2)
_, _, FRASES2 = ed.limpar(TR2)


def falado(tr):
    """As palavras da transcrição do bruto que tocam no vídeo montado, na ordem em que tocam."""
    out = []
    for t in tr:
        out += [ed.norm(w["w"]) for w in TR2["palavras"] if t["s"] <= (w["s"] + w["e"]) / 2 <= t["e"]]
    return " ".join(x for x in out if x)


fixas = {"automatico": False, "modo": "todas",
         "hooks": [{"s": 11.97, "e": 22.11, "texto": "Eu já tinha outros óculos da Ryu, sou apaixonada porque é uma marca que entrega muita qualidade com preço muito justo, mas eu comprei sempre aqui no carrinho laranja, que é a loja oficial do TikTok."},
                   {"s": 29.67, "e": 35.37, "texto": "Esse aqui é um dos modelinhos mais vendidos da marca, porque ele é esse Cat Eye, traz"},
                   {"s": 61.124, "e": 67.644, "meio": True, "texto": "É um óculos extremamente estruturado, super firme e olha essa lente como é uma lente bem confortável para enxergar."}],
         "ctas": [{"s": 71.59, "e": 89.23, "texto": "Essa cor que eu peguei é a cor marrom com dourado, só que no momento que eu tô gravando esse vídeo a cor tinha esgotado, então eu vou tentar deixar em cima do meu nome, se aparecer o carrinho laranja Pra você, aproveita pra escolher a sua cor favorita, porque com essa promoção que a Rio colocou no final de ano, Logo pode esgotar todas as cores."}]}
for nome, comb in (("como foi feito em 12/12", fixas), ("automático", {"automatico": True, "modo": "todas"})):
    combos2, hooks2, ctas2 = M._combinacoes(PLANO2, FRASES2, comb, DUR2, meio=0 if comb is fixas else 3)
    confere(f"IMG 0148 {nome}: gerou {len(combos2)} versões", len(combos2) >= 1)
    for rot, hi, ci, tr in combos2:
        f = falado(tr)
        r = f"IMG 0148 {nome} [{rot or 'única'}]"
        confere(f"{r}: 'isso porque' 1 vez só, sem o 'isso porque o...'", f.count("isso porque") == 1 and "isso porque o isso" not in f)
        confere(f"{r}: 'traz' 1 vez só ('traz uma elegância')", f.count("traz") == 1 and "traz uma elegancia" in f)
        confere(f"{r}: 'logo pode esgotar' 1 vez só", f.count("logo pode esgotar") == 1)
        confere(f"{r}: sem 'um dos formatos' (a tentativa trocada)", "formatos" not in f)
        confere(f"{r}: nenhum pedaço da apresentação perdido",
                all(x in f for x in ("isso porque a lente dele e uma lente mais clara", "rosto redondo",
                                     "extremamente estruturado", "escolher a sua cor favorita", "todas as cores")))
        confere(f"{r}: termina com a CTA", f.endswith("todas as cores"))

# rótulos para as versões
# IMG 0007 (19/12): gancho do meio "...em qualquer formato de rosto." falado SEM pausa antes de "O meu rosto é...".
# A folga do fim do gancho não pode entrar na frase seguinte ("o meu rost-" cortado no meio).
frs = [{"s": 50.0, "e": 53.5, "texto": "Olha que lindo."},
       {"s": 53.865, "e": 59.372, "texto": "Esse é um dos modelos que eu mais amei. Isso porque ele se encaixa em qualquer formato de rosto."},
       {"s": 59.40, "e": 62.0, "texto": "O meu rosto é mais quadrado."}]
trs = [{"s": 49.9, "e": 62.2, "texto": "", "zoom": 1.0}]
fx = M._faixa(trs, {"s": 53.865, "e": 59.372}, 70.0, (), frs)
confere("IMG 0007: gancho do meio termina no fim de 'rosto.' sem puxar o 'O meu rosto' seguinte",
        fx and fx[-1]["e"] <= 59.40 and fx[0]["s"] >= 53.5)
fx2 = M._faixa(trs, {"s": 53.865, "e": 59.372}, 70.0, (), [frs[0], frs[1], {"s": 60.5, "e": 62.0, "texto": "O meu rosto."}])
confere("gancho com pausa depois continua com a folga inteira no fim (não come a última sílaba)",
        abs(fx2[-1]["e"] - (59.372 + M.FOLGA_FIM)) < 0.001)

# PEDIR AJUSTE (19/12, IMG 0007): o editor lê o que a pessoa escreveu na Aprovação. Sem IA aqui (teste offline):
# vale a heurística das aspas + tempo citado.
def _pal(txt, t0, passo=0.3):
    return [{"w": x, "s": round(t0 + k * passo, 3), "e": round(t0 + k * passo + 0.25, 3), "p": 0.95}
            for k, x in enumerate(txt.split())]

pal = (_pal("Esse é um dos modelos que eu mais amei.", 0.0) + _pal("Ele é perfeito para o dia a dia.", 30.0)
       + _pal("Se tiver aparecendo aqui o carrinho", 94.0) + _pal("Se tiver aparecendo o carrinho laranja aqui embaixo, aproveita.", 97.0))
trs = [{"s": -0.1, "e": 2.6, "texto": ""}, {"s": 29.9, "e": 32.6, "texto": ""}, {"s": 33.0, "e": 93.5, "texto": ""},
       {"s": 93.9, "e": 100.7, "texto": ""}]
pedido = ('Faltou cortar uma repetição — aos  58 segundos inicia o CTA "se tiver aparecendo", e depois eu repito '
          'novamente mas da fotma correta. Cortar esse primeiro dos 58 seg')
with mock.patch.object(M, "_ajuste_ia", return_value=None):
    fala0 = M._palavras_no_final(trs, pal, 1.1)
    t_tent = next(w["t"] for w in fala0 if w["w"] == "Se")
    novos, feito = M._aplicar_ajustes(trs, pal, [pedido], 1.1)
    fala1 = [w["w"] for w in M._palavras_no_final(novos, pal, 1.1)]
confere(f"pedir ajuste: a tentativa da CTA (no vídeo em {t_tent:.0f} s) sai e fica a CTA certa",
        " ".join(fala1).endswith("perfeito para o dia a dia. Se tiver aparecendo o carrinho laranja aqui embaixo, aproveita.")
        and fala1.count("Se") == 1 and feito and feito[0]["texto"] == "Se tiver aparecendo aqui o carrinho")
corte = [t for t in novos if t["s"] > 90]
confere("pedir ajuste: o corte começa depois da fala anterior e para antes do 'Se' certo (nenhuma palavra pela metade)",
        not any(t["s"] < 94.5 < t["e"] for t in corte) and any(t["s"] <= 97.0 and t["e"] >= 97.3 for t in corte)
        and all(t["e"] <= 93.5 or t["s"] >= 96.9 for t in novos))
pedido2 = 'Cortou o fim de uma palavra — No gancho inicial, cortou a frase "o meu rosto.." da pra tirar a frase inteira'
pal2 = (_pal("Esse é um dos modelos que eu mais amei.", 0.0) + _pal("Ele tem proteção e é leve.", 10.0)
        + _pal("O meu rosto é mais quadrado.", 30.0))
trs2 = [{"s": -0.1, "e": 2.6, "texto": ""}, {"s": 9.9, "e": 25.0, "texto": ""}, {"s": 29.9, "e": 32.0, "texto": ""}]
with mock.patch.object(M, "_ajuste_ia", return_value=None):
    novos2, feito2 = M._aplicar_ajustes(trs2, pal2, [pedido2], 1.1)
confere("pedir ajuste: pedido sobre o gancho que já foi corrigido NÃO tira a frase boa do meio", novos2 == trs2 and not feito2)
with mock.patch.object(M, "_ajuste_ia", return_value=None):
    novos3, feito3 = M._aplicar_ajustes(trs2, pal2, ["Ajustes solicitados"], 1.1)
confere("pedir ajuste: pedido sem detalhe não muda nada", novos3 == trs2 and not feito3)
with mock.patch.object(M, "_ajuste_ia", return_value=[(0, 13)]):
    novos4, feito4 = M._aplicar_ajustes(trs2, pal2, ["tira tudo"], 1.1)
confere("pedir ajuste: resposta que cortaria quase o vídeo inteiro é ignorada", novos4 == trs2 and not feito4)

print("\n" + ("TUDO OK" if not falhas else f"{len(falhas)} FALHA(S)"))
sys.exit(1 if falhas else 0)
