"""Testes rápidos (sem Modal, sem vídeo) das regras de corte e de ganchos/CTAs.
Rodar:  python testes/rodar_todos.py   (na pasta editaja-nuvem; roda todos os testes)
Casos tirados dos relatos reais (amiga do Eduardo, 27/11 e 30/11)."""
import os as _os, sys as _sys
if not _sys.flags.utf8_mode:          # Windows: força UTF-8 (acentos da transcrição e do plano)
    import subprocess as _sp
    raise SystemExit(_sp.call([_sys.executable, "-X", "utf8"] + _sys.argv))

import pathlib, sys
from unittest import mock

AQUI = pathlib.Path(__file__).resolve().parent
PACOTE = AQUI.parent
sys.modules.setdefault("modal", mock.MagicMock())          # só as funções puras; não precisa do Modal
sys.path[:0] = [str(PACOTE / "editor"), str(PACOTE)]
import editor as ed            # noqa: E402
import modal_app as M          # noqa: E402


def palavras(falas):
    """falas: [(pausa_antes, texto)] -> palavras com tempo (0,3 s por palavra)."""
    ws, t = [], 0.5
    for pausa, txt in falas:
        t += pausa
        for w in txt.split():
            ws.append({"s": round(t, 3), "e": round(t + 0.3, 3), "w": w, "p": 0.95}); t += 0.35
    return ws


def ficou(falas, voz=None):
    ws = palavras(falas)
    manter, _ = ed.limpar_tentativas(ws, voz=voz)
    return " ".join(w["w"] for w, m in zip(ws, manter) if m)


def frases(falas):
    out, t = [], 0.4
    for pausa, txt in falas:
        t += pausa; d = len(txt.split()) * 0.33
        out.append({"s": round(t, 2), "e": round(t + d, 2), "texto": txt}); t += d
    return out, t + 0.5


falhas = []
def confere(nome, ok):
    print(("ok   " if ok else "FALHOU ") + nome)
    if not ok:
        falhas.append(nome)


# ---- tentativas erradas (fica a última)
r = ficou([(0, "Esse óculos tem proteção UV e ainda"), (0.4, "blá blá"),
           (0.8, "Olha só, ele vem com proteção UV de verdade e a armação é super leve.")])
confere("erro + 'blá blá' + recomeço com outras palavras", r.startswith("Olha só"))
ws = palavras([(0, "Esse sérum deixa a pele"), (1.5, "Sabe aquela pele lisinha e iluminada? Esse sérum deixa assim.")])
fim = ws[4]["e"]
voz = [[ws[0]["s"], fim], [fim + 0.3, fim + 0.9], [ws[5]["s"], ws[-1]["e"]]]
manter, _ = ed.limpar_tentativas(ws, voz=voz)
confere("erro + som de boca sem palavra + recomeço diferente", not any(manter[:5]) and all(manter[5:]))
r = ficou([(0, "O tecido dessa camisa é muito"), (1.2, "Repara no tecido, a camisa é leve e não amassa.")])
confere("frase pendurada + recomeço diferente", r.startswith("Repara"))
r = ficou([(0, "Que seja pancada e difícil dele não."), (20, "Que seja pancada e difícil,"),
           (1.0, "que seja um presentaço."), (3.5, "E difícil de ele não gostar.")])
confere("caso real 27/11: 'que seja pancada' sai, fica 'presentaço'", "pancada" not in r and "presentaço" in r)
r = ficou([(0, "Gente, que loucura é esse preço dos óculos com proteção UV?"),
           (2.0, "Você não vai acreditar no preço desses óculos com proteção UV."),
           (2.0, "Achei os óculos com proteção UV mais baratos do carrinho laranja.")])
confere("ganchos alternativos completos NÃO são cortados", r.count("UV") == 3)
r = ficou([(0, "Esse óculos tem proteção UV."), (0.5, "A proteção UV é certificada e o óculos é leve.")])
confere("frases seguidas do mesmo assunto NÃO são cortadas", r.count("UV") == 2)
r = ficou([(0, "Esse aqui é falso,"), (0.4, "falso,"), (0.4, "esse aqui é o original.")])
confere("'esse é falso, falso, esse é o original' fica inteiro", r.startswith("Esse aqui é falso"))

# ---- ganchos e CTAs em vídeo longo (5 + 5)
G = [[(0, "Gente, que loucura é essa esse preço aqui no carrinho laranja para esses óculos com proteção UV?")],
     [(2.2, "Você não vai acreditar no preço desses óculos de sol."), (0.5, "E ainda tem proteção UV.")],
     [(2.5, "Achei os óculos mais baratos do carrinho laranja e eles são lindos demais.")],
     [(1.8, "Se você está procurando um óculos bonito e barato pro verão,"), (0.4, "para tudo e olha isso aqui.")],
     [(2.0, "Olha o que eu comprei por menos de vinte reais no carrinho laranja.")]]
CORPO = [(2.4, "Eles chegaram aqui nessa caixinha bem protegidos."), (0.6, "Vem com a flanela e com o estojo."),
         (0.8, "A armação é super leve e não aperta o rosto."), (1.1, "Eu comprei em várias cores."),
         (0.9, "A lente é escura na medida certa."), (1.4, "E o melhor é que tem proteção UV de verdade."),
         (0.8, "Eu fiquei apaixonada pelo modelo gatinho."), (0.9, "A qualidade surpreendeu muito pelo preço."),
         (1.0, "As hastes são firmes e as dobradiças são de metal."), (0.8, "E a entrega foi super rápida.")]
C = [[(2.3, "Que bom que eles conseguiram fazer reposição para a gente aproveitar esse precinho de Black Friday."),
      (0.5, "Vou deixar para você garantir o seu aqui no carrinho laranja em cima do meu nome.")],
     [(2.0, "E além de tudo isso, chegou muito rápido na minha casa, tá?"),
      (0.5, "Então aproveita essa promoção e já escolha sua cor favorita aqui no carrinho laranja.")],
     [(2.1, "Dá até medo de não aproveitar rápido essa oportunidade."), (0.5, "Clica aqui no carrinho laranja.")],
     [(2.4, "Precinho baixo e ainda chega rapidinho na sua casa."), (0.5, "Aproveita enquanto está disponível aqui no carrinho laranja.")],
     [(1.0, "Tem coisa que a gente nem questiona, né?"), (0.5, "Eu aproveitei e comprei os meus, então aproveita e já garante os seus.")]]
fr, dur = frases([x for g in G for x in g] + CORPO + [x for c in C for x in c])
h, c = M._heuristica_hooks_ctas(fr, dur)
confere(f"vídeo longo: 5 ganchos (achou {len(h)})", len(h) == 5)
confere(f"vídeo longo: 5 CTAs (achou {len(c)})", len(c) == 5)
plano = {"trechos": [{"s": x["s"] - 0.06, "e": x["e"] + 0.12, "texto": x["texto"], "zoom": 1.0} for x in fr], "removidos": []}
combos, _, _ = M._combinacoes(plano, fr, {"automatico": False, "hooks": h, "ctas": c}, dur)
inicios = {tr[0]["texto"] for _, _, _, tr in combos}
confere(f"cada versão começa com um gancho diferente ({len(inicios)} inícios em {len(combos)} versões)",
        len(inicios) == len(h))
sem_outros = all(sum(1 for t in tr if any(abs(t["s"] - (x["s"] - 0.06)) < 0.2 for x in h)) == 1 for _, _, _, tr in combos)
confere("nenhuma versão leva os outros ganchos no meio", sem_outros)

fr, dur = frases([(0, "Esse sérum mudou a minha pele em uma semana."), (1.6, "Olha essa textura."),
                  (1.5, "Você passa de manhã e de noite."), (1.4, "Ele tem vitamina C."), (1.8, "Garante o seu no carrinho laranja.")])
h, c = M._heuristica_hooks_ctas(fr, dur)
confere("vídeo com 1 gancho: não inventa alternativas", len(h) == 1 and len(c) == 1)
fr, dur = frases([(0, "Quer dar de presente?"), (9.5, "Quer presentear o seu marido?"), (4, "Quer um presente de Natal para o seu marido?"),
                  (36, "Que seja um presentaço."), (3.8, "E difícil de ele não gostar."),
                  (7.7, "Vou deixar pra você no carrinho laranja, aproveita porque tá com precinho de Black Friday."),
                  (6.2, "Então corre garantir esse presente de Natal antecipado.")])
h, c = M._heuristica_hooks_ctas(fr, dur)
confere(f"caso real 27/11: 3 ganchos e 2 CTAs (achou {len(h)} e {len(c)})", len(h) == 3 and len(c) == 2)

# ---- relato 08/12 (Natana, relógio Saint-Germain): palavras cortadas no fim das falas
ws = palavras([(0, "E mais uma vez a Saint-Germain acertou demais nesse relógio"), (0.35, "da Saint-Germain"),
               (0.5, "porque o relógio da Saint-Germain é lindo e tem pulseira de aço.")])
manter, _ = ed.limpar_tentativas(ws)
confere("pedaço sem ponto que repete a marca NÃO é tentativa (palavras do fim ficam)", all(manter))
ws = palavras([(0, "Ele tem pulseira de aço e o fundo é madrepérola."), (0.7, "Maravilhoso."),
               (0.8, "E o fecho é bem firme.")])
manter, _ = ed.limpar_tentativas(ws)
confere("palavra que fecha a frase sozinha ('Maravilhoso.') fica", all(manter))
r = ficou([(0, "O tecido dessa camisa é muito"), (1.2, "Repara no tecido, a camisa é leve e não amassa.")])
confere("tentativa pendurada continua saindo", r.startswith("Repara"))
r = ficou([(0, "Esse presente é pro seu, pro seu marido.")])
confere("gagueira no meio da frase continua saindo ('pro seu, pro seu')", r == "Esse presente é pro seu marido.")
r = ficou([(0, "Quer"), (1.0, "Quer presentear alguém neste Natal?")])
confere("'Quer' solto antes do recomeço continua saindo", r == "Quer presentear alguém neste Natal?")

# ---- relato 08/12: 5 ganchos achados e NENHUMA CTA (corpo e CTAs colados, pausas curtas)
G5 = [[(0, "Quem pagou esse preço nesse relógio da Saint-Germain vai dar pulo de ódio.")],
      [(2.0, "Eu tô com pena de quem pagou o preço cheio nesse relógio da Saint-Germain.")],
      [(2.5, "O melhor presente que você vai poder comprar é esse relógio da Saint-Germain.")],
      [(2.2, "Se eu gostaria de ganhar esse relógio de presente, mas é claro que sim!")],
      [(2.4, "Não dá pra acreditar no precinho que tá saindo esse relógio da Saint-Germain.")]]
CORPO2 = [(2.0, "E mais uma vez a Saint-Germain acertou demais nesse relógio."), (0.6, "Olha que lindo esse mostrador."),
          (0.5, "A pulseira é de aço e não dá alergia."), (0.7, "O fundo é madrepérola e brilha muito."),
          (0.6, "Ele é resistente à água e tem garantia."), (0.5, "Vem nessa caixinha linda, perfeito pra presente."),
          (0.6, "Eu amei o tamanho dele no pulso."), (0.5, "Combina com tudo, do dia a dia até uma festa."),
          (0.7, "As cores são lindas e tem várias opções."), (0.6, "E o acabamento é impecável."),
          (0.5, "Eu uso todos os dias e não descasca nada."), (0.6, "É um relógio que parece muito mais caro.")]
C3 = [[(0.9, "Aproveita porque agora no final do ano eles estão com o precinho diferenciado."),
       (0.4, "Garante o seu aqui no carrinho laranja.")],
      [(0.9, "Corre lá no carrinho laranja e garante o seu antes que acabe.")],
      [(0.9, "Vou deixar pra você aqui no carrinho laranja com preço de final de ano.")]]
fr, dur = frases([x for g in G5 for x in g] + CORPO2 + [x for c in C3 for x in c] + [(0.6, "Beijo!")])
h, c = M._heuristica_hooks_ctas(fr, dur)
confere(f"caso 08/12: 5 ganchos (achou {len(h)})", len(h) == 5)
confere(f"caso 08/12: 3 CTAs mesmo coladas no corpo (achou {len(c)})", len(c) == 3)
confere("caso 08/12: corpo não vira CTA", all("acabamento" not in x["texto"] for x in c))
plano = {"trechos": [{"s": x["s"] - 0.06, "e": x["e"] + 0.12, "texto": x["texto"], "zoom": 1.0} for x in fr], "removidos": []}
combos, _, _ = M._combinacoes(plano, fr, {"automatico": False, "hooks": h, "ctas": c}, dur)
confere(f"caso 08/12: 5 x 3 passa de 12 -> 1 versão por gancho, todas as CTAs usadas (gerou {len(combos)})",
        len(combos) == 5 and {ci for _, _, ci, _ in combos} == {0, 1, 2})
uma = combos[0][3]
confere("cada versão leva só 1 CTA no fim", sum(1 for t in uma if "carrinho laranja" in t["texto"]) == 1)
# sobra entre ganchos (take de gancho não marcado) não entra no corpo
plano2 = dict(plano, trechos=plano["trechos"] + [{"s": h[1]["e"] + 0.6, "e": h[1]["e"] + 1.0, "texto": "xx", "zoom": 1.0}])
plano2["trechos"].sort(key=lambda t: t["s"])
combos2, _, _ = M._combinacoes(plano2, fr, {"automatico": False, "hooks": h, "ctas": c}, dur)
confere("sobra entre os ganchos não entra no corpo", all(t["texto"] != "xx" for _, _, _, tr in combos2 for t in tr[1:]))

# ---- headline automática curta (não a fala inteira)
for g in [x[0][1] for x in G5] + ["Eu tô com pena de quem pagou o preço cheio nesse Labelle da Saint -Germain, porque "
                                  "agora ele tá com preço de final de ano aqui no carrinho laranja."]:
    hl = M._headline_heuristica(g)
    confere(f"headline curta: '{hl}'", 2 <= len(hl.split()) <= 8 and len(hl) <= 48 and not hl.endswith(".")
            and "carrinho" not in hl)
confere("headline de alerta mantém 'cuidado'", "uidado" in M._headline_heuristica("Gente, cuidado com esse sérum falso!"))
confere("headline em pergunta mantém '?'", M._headline_heuristica("Quer presentear o seu marido?").endswith("?"))

# ---- ganchos do meio (pedido de 08/12): versões que abrem com um trecho forte da apresentação
fr, dur = frases([(0, "Gente, olha o relógio que chegou aqui pra mim.")] + [
    (1.4, "Ele veio nessa caixinha linda."), (0.6, "E a pulseira é de aço inoxidável."),
    (0.7, "Uau, olha o brilho desse mostrador!"), (0.6, "Ele tem fundo de madrepérola."),
    (0.8, "E o melhor, ele custa menos de cem reais."), (0.6, "Eu uso todo dia e combina com tudo."),
    (0.7, "Parece muito mais caro do que é, sério."), (0.6, "E ainda é resistente à água."),
    (1.5, "Garante o seu aqui no carrinho laranja.")])
plano = {"trechos": [{"s": x["s"] - 0.06, "e": x["e"] + 0.12, "texto": x["texto"], "zoom": 1.0} for x in fr], "removidos": []}
sem, _, _ = M._combinacoes(plano, fr, {"automatico": True}, dur)
confere("sem a opção: continua 1 vídeo só", len(sem) == 1)
combos, hs, cs = M._combinacoes(plano, fr, {"automatico": True}, dur, meio=3)
meio = [h for h in hs if h.get("meio")]
confere(f"ganchos do meio: achou {len(meio)} ({' | '.join(h['texto'] for h in meio)})", 2 <= len(meio) <= 3)
confere("o 'uau' do meio vira gancho", any("Uau" in h["texto"] for h in meio))
confere("preço do meio vira gancho", any("cem reais" in h["texto"] for h in meio))
confere("CTA não vira gancho do meio", all("carrinho" not in h["texto"] for h in meio))
confere(f"versões: original + {len(meio)} do meio (gerou {len(combos)})", len(combos) == 1 + len(meio))
v_meio = [c for c in combos if c[0] and c[0].startswith("Gancho do meio")]
ok = all(tr[0]["texto"] == hs[hi]["texto"] or hs[hi]["texto"].startswith(tr[0]["texto"].split()[0]) for _, hi, _, tr in v_meio)
confere("cada versão do meio ABRE com o trecho forte", ok)
# (mudou em 11/12: antes o trecho também ficava no lugar dele e a mesma frase era falada 2x no vídeo)
uau = [tr for _, hi, _, tr in v_meio if "Uau" in hs[hi]["texto"]]
confere("o trecho do meio abre o vídeo e NÃO se repete depois",
        uau and all(sum(t["texto"].count("Uau") for t in tr) == 1 and tr[-1]["texto"].startswith("Garante") for tr in uau))
confere("o resto da apresentação continua inteiro",
        all(sum(1 for t in tr if "madrepérola" in t["texto"] or "resistente" in t["texto"]) >= 1 for _, _, _, tr in v_meio))
confere("versão do meio não leva o gancho original", all(not any(t["texto"].startswith("Gente, olha o relógio") for t in tr)
                                                         for _, _, _, tr in v_meio))
fr, dur = frases([x for g in G5 for x in g] + CORPO2 + [x for c in C3 for x in c])
plano = {"trechos": [{"s": x["s"] - 0.06, "e": x["e"] + 0.12, "texto": x["texto"], "zoom": 1.0} for x in fr], "removidos": []}
h, c = M._heuristica_hooks_ctas(fr, dur)
combos, hs, cs = M._combinacoes(plano, fr, {"automatico": False, "hooks": h, "ctas": c}, dur, meio=2)
meio = [x for x in hs if x.get("meio")]
confere(f"5 ganchos + ganchos do meio: só do corpo ({len(meio)}: {' | '.join(x['texto'] for x in meio)})",
        len(meio) >= 1 and all(x["s"] > h[-1]["e"] and x["e"] < c[0]["s"] for x in meio))
confere("rótulos 'Gancho do meio'", any((r or "").startswith("Gancho do meio") for r, _, _, _ in combos))

print("\n" + ("TUDO OK" if not falhas else f"{len(falhas)} FALHA(S)"))
sys.exit(1 if falhas else 0)
