"""Testes rápidos (sem Modal, sem vídeo) das regras de corte e de ganchos/CTAs.
Rodar na pasta do repositório:  python worker/testes/teste_cortes_ganchos.py
Casos tirados dos relatos reais (amiga do Eduardo, 27/11 e 30/11)."""
import pathlib, sys
from unittest import mock

AQUI = pathlib.Path(__file__).resolve().parent
PACOTE = AQUI.parent / "nuvem" / "editaja-nuvem"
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

print("\n" + ("TUDO OK" if not falhas else f"{len(falhas)} FALHA(S)"))
sys.exit(1 if falhas else 0)
