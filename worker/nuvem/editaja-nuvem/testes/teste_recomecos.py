"""Testes da regra "fica só a última tentativa" para RECOMEÇOS DE FRASE (relato de 18/12, vídeo IMG 0148 da Natana:
ficou "isso porque... isso porque ele tem..." no vídeo).

Três partes:
  1) os jeitos de errar e recomeçar que já vimos (com e sem pausa, com "...", com vírgula, no começo da fala ou
     colado no fim da frase anterior, "por que" x "porque", palavra cortada);
  2) GERADOS: pega frases reais de roteiro e, em cada uma, simula a pessoa errando de vários jeitos (1 a 4 palavras
     do começo, pausa de 0,35 s a 3 s, com/sem reticências, sozinho ou colado na frase anterior). O resultado
     tem que ser exatamente o roteiro sem o erro;
  3) FALA NORMAL que repete palavras de propósito ("falso, falso", "muito, muito", "porque é leve, porque é bonito",
     "para mim. Para mim ficou...") e roteiros reais inteiros: nada pode sair.
Rodar: python testes/rodar_todos.py"""
import os as _os, sys as _sys
if not _sys.flags.utf8_mode:
    import subprocess as _sp
    raise SystemExit(_sp.call([_sys.executable, "-X", "utf8"] + _sys.argv))

import itertools, json, pathlib, re, sys
from unittest import mock

AQUI = pathlib.Path(__file__).resolve().parent
PACOTE = AQUI.parent
sys.modules.setdefault("modal", mock.MagicMock())
sys.path[:0] = [str(PACOTE / "editor"), str(PACOTE)]
import editor as ed  # noqa: E402

falhas = []
def confere(nome, ok, detalhe=""):
    print(("ok   " if ok else "FALHOU ") + nome + ("" if ok else f"\n        -> {detalhe}"))
    if not ok:
        falhas.append(nome)


def palavras(falas):
    """falas: [(pausa_antes, texto)] -> palavras com tempo (0,3 s por palavra, 0,05 s entre palavras)."""
    ws, t = [], 0.5
    for pausa, txt in falas:
        t += pausa
        for w in txt.split():
            ws.append({"s": round(t, 3), "e": round(t + 0.3, 3), "w": w, "p": 0.95}); t += 0.35
    return ws


def ficou(falas):
    ws = palavras(falas)
    manter, _ = ed.limpar_tentativas(ws)
    return " ".join(w["w"] for w, m in zip(ws, manter) if m)


# ---------------------------------------------------------------- 1) jeitos de errar já vistos
CASOS = [
    ("caso real: 'Isso porque...' [pausa] 'Isso porque ele tem'",
     [(0, "Isso porque..."), (0.8, "Isso porque ele tem uma lente clara.")], "Isso porque ele tem uma lente clara."),
    ("'por que' x 'porque' (a transcrição escreve diferente)",
     [(0, "Isso por que..."), (0.8, "Isso porque ele tem uma lente clara.")], "Isso porque ele tem uma lente clara."),
    ("sem pausa: 'isso porque isso porque ele tem'",
     [(0, "Isso porque isso porque ele tem uma lente clara.")], "isso porque ele tem uma lente clara."),
    ("sem pausa, escrita diferente: 'isso por que isso porque'",
     [(0, "Isso por que isso porque ele tem uma lente clara.")], "isso porque ele tem uma lente clara."),
    ("com vírgula: 'Isso porque, isso porque ele tem'",
     [(0, "Isso porque, isso porque ele tem uma lente clara.")], "isso porque ele tem uma lente clara."),
    ("COLADO no fim da frase anterior: 'A lente é clara, isso porque...' [pausa] 'isso porque ele tem'",
     [(0, "A lente é clara, isso porque..."), (1.0, "isso porque ele tem proteção UV.")],
     "A lente é clara, isso porque ele tem proteção UV."),
    ("colado + escrita diferente",
     [(0, "A lente é clara, isso por que..."), (1.0, "isso porque ele tem proteção UV.")],
     "A lente é clara, isso porque ele tem proteção UV."),
    ("colado sem pontuação nenhuma",
     [(0, "A lente é clara isso porque ele"), (0.9, "isso porque ele tem proteção UV.")],
     "A lente é clara isso porque ele tem proteção UV."),
    ("colado, 4 palavras repetidas",
     [(0, "A lente é clara, isso porque ele tem"), (0.8, "isso porque ele tem proteção UV.")],
     "A lente é clara, isso porque ele tem proteção UV."),
    ("palavra cortada no meio: 'isso porque e-' / 'isso porque ele'",
     [(0, "A lente é clara, isso porque e-"), (0.7, "isso porque ele tem proteção UV.")],
     "A lente é clara, isso porque ele tem proteção UV."),
    ("1 palavra de ligação: 'leve e...' [pausa] 'e não aperta'",
     [(0, "Ela é muito leve e..."), (0.9, "e não aperta o rosto.")], "Ela é muito leve e não aperta o rosto."),
    ("1 palavra de ligação: 'que...' [pausa] 'que não aperta'",
     [(0, "Ela é muito leve, que..."), (0.9, "que não aperta o rosto.")], "Ela é muito leve, que não aperta o rosto."),
    ("pausa longa (2,5 s) antes de recomeçar",
     [(0, "Isso porque..."), (2.5, "Isso porque ele tem uma lente clara.")], "Isso porque ele tem uma lente clara."),
    ("com 'é...' de enchimento no meio",
     [(0, "Isso porque... é..."), (0.8, "isso porque ele tem uma lente clara.")], "isso porque ele tem uma lente clara."),
    ("errou 2 vezes: 'isso porque...' 'isso porque...' 'isso porque ele tem'",
     [(0, "A lente é clara, isso porque..."), (0.8, "isso porque..."), (0.8, "isso porque ele tem proteção UV.")],
     "A lente é clara, isso porque ele tem proteção UV."),
    ("'pra' x 'para': 'Serve pra...' [pausa] 'Serve para rosto redondo'",
     [(0, "Serve pra..."), (0.8, "Serve para rosto redondo também.")], "Serve para rosto redondo também."),
    ("no meio de frase longa: 'lindo porque ele' [pausa] 'porque ele tem'",
     [(0, "Esse óculos é lindo porque ele"), (0.7, "porque ele tem um formato gatinho.")],
     "Esse óculos é lindo porque ele tem um formato gatinho."),
    # casos reais da Natana achados na bateria de 18/12 (transcrições brutas)
    ("IMG 4954: 'Vem com essa aqui.' [pausa] 'Vem com essa case para você proteger o seu óculos.'",
     [(0, "Vem com essa aqui."), (0.36, "Vem com essa case para você proteger o seu óculos.")],
     "Vem com essa case para você proteger o seu óculos."),
    ("IMG 4954: refez a frase depois de se enrolar ('não é tradicional') e parar 3 s",
     [(0, "Tem detalhes no prateado."), (0.6, "É aquele óculos elegante."), (0.4, "Pra uma mulher mais tradicional, não é tradicional."),
      (3.4, "É aquele óculos elegante para uma mulher mais clássica.")],
     "Tem detalhes no prateado. É aquele óculos elegante para uma mulher mais clássica."),
    ("bateria de áudio: a transcrição pôs ponto no erro ('funcionalidades.' [2 s] 'entre várias outras funcionalidades para')",
     [(0, "Como estresse, ciclo menstrual, entre várias outras funcionalidades."),
      (2.0, "Entre várias outras funcionalidades para você usar.")],
     "Como estresse, ciclo menstrual, Entre várias outras funcionalidades para você usar."),
    ("bateria de áudio: 'espumando pela boca, porque dá uma.' [1,2 s] 'Porque dá uma olhada'",
     [(0, "Deve estar espumando pela boca, porque dá uma."), (1.2, "Porque dá uma olhada no preço.")],
     "Deve estar espumando pela boca, Porque dá uma olhada no preço."),
    ("IMG 4954: palavra dobrada 'esse óculos aqui, aqui, inclusive'",
     [(0, "Esse óculos aqui, aqui, inclusive é um óculos poderoso.")], "Esse óculos aqui, inclusive é um óculos poderoso."),
    # repetição colada do começo de uma frase: fica 1 vez só e a frase continua natural
    ("repetição colada: 'esse detalhe, esse detalhe dourado'",
     [(0, "Olha esse detalhe,"), (0.5, "esse detalhe dourado é o que deixa ele chique.")],
     "Olha esse detalhe dourado é o que deixa ele chique."),
    ("repetição colada: 'todo dia, todo dia mesmo'",
     [(0, "Eu uso todo dia,"), (0.4, "todo dia mesmo, e ele continua perfeito.")],
     "Eu uso todo dia mesmo, e ele continua perfeito."),
]
for nome, falas, esperado in CASOS:
    r = ficou(falas)
    confere(nome, r == esperado, r)

# ---------------------------------------------------------------- 2) erros gerados em frases reais de roteiro
ROTEIRO = [
    "Isso porque ele tem uma lente clara que deixa o olhar mais aberto.",
    "Esse aqui é um dos modelinhos mais vendidos da marca.",
    "O que eu gosto é que ele consegue acompanhar aqui na lateral.",
    "Ele também tem proteção contra raios UV.",
    "É um óculos extremamente estruturado e super firme.",
    "Serve para rosto quadrado e para rosto redondo.",
    "Eu já tinha outros óculos da marca e sou apaixonada.",
    "Então eu vou tentar deixar no carrinho laranja em cima do meu nome.",
    "Porque com essa promoção de final de ano pode esgotar todas as cores.",
    "Vem com essa case de couro que é a marca registrada.",
    "Que é a loja oficial do TikTok.",
    "E olha esses detalhes dourados na lateral.",
    "Tá tão barato que tem gente duvidando que seja original.",
    "Pra quem tem o rosto mais largo ele fica perfeito.",
]
ANTES = "A lente é clara"
LIGACAO = ed.PENDURADAS | ed.CONECTIVOS | ed.NOVA_ORACAO
total = certos = 0
erros = []
for frase, L, pausa, fim, colado in itertools.product(ROTEIRO, (1, 2, 3, 4), (0.35, 0.8, 1.5, 3.0),
                                                       ("...", ",", ""), (False, True)):
    ws = frase.split()
    if L >= len(ws) - 2:
        continue
    if L == 1 and ed.norm(ws[0]) not in LIGACAO:
        continue        # 1 palavra solta que não é de ligação ("Esse... esse aqui") é coberta por outra regra
    pedaco = " ".join(ws[:L]).rstrip(".,") + fim
    pedaco = pedaco.replace("porque", "por que") if L >= 2 and "porque" in pedaco.lower() and fim == "..." else pedaco
    if colado:
        falas = [(0, ANTES + ", " + pedaco[0].lower() + pedaco[1:]), (pausa, frase[0].lower() + frase[1:])]
        esperado = ANTES + ", " + frase[0].lower() + frase[1:]
    else:
        falas = [(0, ANTES + "."), (0.8, pedaco), (pausa, frase)]
        esperado = ANTES + ". " + frase
    total += 1
    r = ficou(falas)
    if r == esperado:
        certos += 1
    else:
        erros.append(f"{falas} -> {r}")
confere(f"erros gerados em frases de roteiro: {certos} de {total} corrigidos", certos == total,
        "\n           ".join(erros[:8]))

# ---------------------------------------------------------------- 3) fala normal: nada pode sair
NORMAIS = [
    [(0, "Falso, falso."), (0.8, "Esse aqui é o original.")],
    [(0, "É muito, muito bom.")],
    [(0, "Eu amei porque é leve,"), (0.5, "porque é bonito e porque é barato.")],
    [(0, "Comprei um para mim."), (0.8, "Para mim ficou perfeito.")],
    [(0, "Essa é a cor marrom."), (0.8, "A cor marrom é a mais vendida.")],
    [(0, "Serve para rosto quadrado"), (0.5, "e serve para rosto redondo.")],
    [(0, "Sabe por quê?"), (0.6, "Porque ele não pesa nada.")],
    [(0, "Ele é leve."), (0.6, "Leve de verdade, você nem sente no rosto.")],
    [(0, "Tem na cor preta, tem na cor marrom e tem na cor dourada.")],
    [(0, "Esse é falso, esse é falso"), (0.6, "e esse aqui é o original.")],
    [(0, "Ele é lindo,"), (0.4, "é confortável e é barato.")],
    [(0, "Corre, corre que vai acabar.")],
    [(0, "Esse aqui é falso,"), (1.0, "e esse aqui é falso também.")],
    [(0, "Não, não, não pode comprar fora da loja oficial.")],
    [(0, "Ele é lindo."), (0.6, "Combina com tudo, não é?"), (1.5, "Ele é lindo demais.")],
    [(0, "É um óculos leve."), (0.6, "Eu uso todo dia no trabalho."), (1.5, "É um óculos leve e resistente.")],
    [(0, "Tem na cor preta."), (0.6, "Tem na cor marrom."), (0.6, "E tem na cor dourada.")],
    [(0, "Serve para rosto quadrado."), (0.6, "Serve para rosto redondo.")],
    [(0, "Ele é leve,"), (0.6, "ele é bonito"), (0.5, "e ele é barato.")],
    [(0, "Primeiro ponto, a qualidade."), (0.7, "Segundo ponto, o preço.")],
]
for falas in NORMAIS:
    esperado = " ".join(t for _, t in falas)
    r = ficou(falas)
    confere(f"fala normal fica inteira: {esperado[:60]}", r == esperado, r)

# roteiros sem erro montados ao acaso com as frases acima (ordem, pausas e pontuação diferentes): nada pode sair
import random
rnd = random.Random(18122026)
cortou = []
for _ in range(400):
    frs = rnd.sample(ROTEIRO, 6)
    falas = [(0 if k == 0 else rnd.choice((0.3, 0.5, 0.8, 1.2, 2.0)),
              f if rnd.random() < 0.6 else f.rstrip(".") + ",") for k, f in enumerate(frs)]
    esperado = " ".join(t for _, t in falas)
    r = ficou(falas)
    if r != esperado:
        cortou.append(f"{esperado} -> {r}")
confere(f"400 roteiros sem erro: nenhuma fala boa cortada ({400 - len(cortou)} de 400 inteiros)", not cortou,
        "\n           ".join(cortou[:5]))

# TODOS OS VÍDEOS REAIS DELA (transcrição original, com os erros que ela cometeu de verdade): o editor tira
# EXATAMENTE estas tentativas, nem mais nem menos (conferido uma a uma em 18/12)
ESPERADO = {
    "38fd5ece_transcricao.json": [],
    "img0008_transcricao.json": ["O que eu gosto é ele com...", "então..."],
    "img0148_transcricao.json": ["Esse aqui é um dos formatos mais vendidos,", "traz", "isso porque o...", "logo pode esgotar,"],
    "img4553_transcricao.json": [],
    "img4731_transcricao.json": ["É um óculos..."],
    "img4939_transcricao.json": ["Aproveita porque..."],
    "img4954_transcricao.json": ["aqui,", "Vem com essa aqui.",
                                 "é aquele óculos elegante. \"Prauma mulher maestraciona, não é tracionar\"."],
}
for nome, esperado in ESPERADO.items():
    tr = json.loads((AQUI / "casos" / nome).read_text(encoding="utf-8"))
    _, rem = ed.limpar_tentativas([dict(w) for w in tr["palavras"]], voz=tr.get("trechos_voz"))
    tirou = [r["texto"] for r in rem]
    confere(f"vídeo real {nome.split('_')[0]}: tira só os erros dela ({len(esperado)})", tirou == esperado, tirou)

# ERROS INSERIDOS NA FALA REAL DELA: em cada começo de frase das transcrições reais (palavras e tempos de verdade),
# copia de 2 a 4 palavras e cola antes, como quem erra e recomeça (com "...", com vírgula ou sem nada; pausa de
# 0,4 s a 2 s). O resultado tem que ser EXATAMENTE a fala sem o erro, igual à edição do vídeo sem erro.
def _fala(ws, m):
    return " ".join(ed.norm(w["w"]) for w, x in zip(ws, m) if x)


tot = certos = 0
erros_reais = []
for arq in sorted((AQUI / "casos").glob("*_transcricao.json")):
    base = json.loads(arq.read_text(encoding="utf-8"))["palavras"]
    mb, _ = ed.limpar_tentativas([dict(w) for w in base])
    for k in range(1, len(base) - 6):
        if not mb[k] or not (re.search(r"[.?!,]$", base[k - 1]["w"]) or base[k]["s"] - base[k - 1]["e"] > 0.25):
            continue
        for L, fim, pausa in itertools.product((2, 3, 4), ("...", "", ","), (0.4, 1.0, 2.0)):
            if any(re.search(r"[.?!]$", w["w"]) for w in base[k:k + L]):
                continue
            frag = [dict(w) for w in base[k:k + L]]
            frag[-1]["w"] = re.sub(r"[.,…]+$", "", frag[-1]["w"]) + fim
            d = frag[-1]["e"] - frag[0]["s"] + pausa
            novo = base[:k] + frag + [dict(w, s=w["s"] + d, e=w["e"] + d) for w in base[k:]]
            m, _ = ed.limpar_tentativas([dict(w) for w in novo])
            tot += 1
            if _fala(novo, m) == _fala(base, mb):
                certos += 1
            else:
                erros_reais.append(f"{arq.name}: '{' '.join(w['w'] for w in frag)}' antes de "
                                   f"'{' '.join(w['w'] for w in base[k:k + 8])}'")
confere(f"erros inseridos na fala real dela: {certos} de {tot} corrigidos", certos == tot,
        "\n           ".join(erros_reais[:8]))

# 2ª ESCUTA: a transcrição juntou o "isso porque... isso porque" num só. O trecho de voz que ficou sem palavra é
# ouvido de novo sozinho; o que repete a fala de perto entra, e a regra de recomeço tira.
def _w(txt, t0, passo=0.3):
    return [{"w": x, "s": round(t0 + k * passo, 3), "e": round(t0 + k * passo + 0.25, 3), "p": 0.95}
            for k, x in enumerate(txt.split())]

principal = _w("A lente é clara,", 0.5) + _w("isso porque ele tem proteção UV.", 3.0)   # sem o 1º "isso porque"
voz = [[0.5, 2.6], [3.0, 4.8]]                       # mas tem voz até 2,6 s: o "isso porque..." está lá
ouviu = lambda a, b: _w("A lente é clara, isso porque...", 0.5) if a < 1 else _w("isso porque ele tem proteção UV.", 3.0)
junto = ed.segunda_escuta([dict(w) for w in principal], voz, ouviu)
confere("2ª escuta: acha o 'isso porque...' que a transcrição tinha juntado",
        [w["w"] for w in junto if w.get("escuta2")] == ["isso", "porque..."])
m, _ = ed.limpar_tentativas(junto)
r = " ".join(w["w"] for w, x in zip(junto, m) if x)
confere("2ª escuta + regra de recomeço: fica 'A lente é clara, isso porque ele tem proteção UV.'",
        r == "A lente é clara, isso porque ele tem proteção UV.", r)
ouviu_inventou = lambda a, b: _w("A lente é clara, obrigado pessoal", 0.5) if a < 1 else []
junto = ed.segunda_escuta([dict(w) for w in principal], voz, ouviu_inventou)
confere("2ª escuta: palavra que não repete nada por perto (invenção) NÃO entra", not any(w.get("escuta2") for w in junto))
sem_buraco = ed.segunda_escuta([dict(w) for w in principal], [[0.5, 1.6], [3.0, 4.8]], lambda a, b: 1 / 0)
confere("2ª escuta: erro na 2ª escuta não quebra nada (fica a transcrição normal)",
        len(sem_buraco) == len(principal))

# 2ª ESCUTA, jeito que a 3ª rodada da bateria mostrou (tempos reais do IMG 0148 com o erro inserido): o Whisper
# escreve a tentativa "mas também" e ENGOLE o recomeço, esticando o "tem" (0,55 s) por cima dele. Nenhum tempo vazio.
def _t(lista):
    return [{"w": w, "s": s, "e": e, "p": 0.95} for w, s, e in lista]

principal = _t([("Traz", 9.70, 10.04), ("uma", 10.04, 10.20), ("elegância,", 10.20, 10.68), ("mas", 10.84, 10.89),
                ("também", 10.89, 11.18), ("tem", 11.74, 12.29), ("uma", 12.29, 12.46), ("pontinha", 12.46, 13.02),
                ("de", 13.02, 13.18), ("sexy,", 13.18, 13.57)])
voz = [[9.766, 11.218], [11.736, 13.657]]
ouviu = lambda a, b: (_t([("mas", 11.76, 11.86), ("também", 11.86, 12.10), ("tem", 12.10, 12.29), ("uma", 12.29, 12.46),
                          ("pontinha", 12.46, 13.02), ("de", 13.02, 13.18), ("sexy,", 13.18, 13.57)])
                      if a > 11 else _t([("Traz", 9.70, 10.04), ("uma", 10.04, 10.20), ("elegância,", 10.20, 10.68),
                                         ("mas", 10.84, 10.89), ("também", 10.89, 11.18)]))
junto = ed.segunda_escuta([dict(w) for w in principal], voz, ouviu)
confere("2ª escuta: acha o recomeço 'mas também' escondido no 'tem' esticado (sem tempo vazio)",
        [w["w"] for w in junto if w.get("escuta2")] == ["mas", "também"], [w["w"] for w in junto])
m, _ = ed.limpar_tentativas(junto)
fica = [w for w, x in zip(junto, m) if x]
r = " ".join(w["w"] for w in fica)
confere("2ª escuta + recomeço: fica 'Traz uma elegância, mas também tem uma pontinha de sexy,' com o 'mas também' "
        "DEPOIS da pausa", r == "Traz uma elegância, mas também tem uma pontinha de sexy,"
        and next(w for w in fica if w["w"] == "mas")["s"] > 11.5, r)
# fala normal com pausa no meio da frase: a 2ª escuta ouve igual e nada muda
ouviu_igual = lambda a, b: [dict(w) for w in principal if a - 0.05 <= (w["s"] + w["e"]) / 2 <= b + 0.05]
igual = ed.segunda_escuta([dict(w) for w in principal], voz, ouviu_igual)
confere("2ª escuta: quando ouve a mesma coisa, a transcrição fica igual",
        [(w["w"], w["s"]) for w in igual] == [(w["w"], w["s"]) for w in principal])
# 2ª escuta que escreve tudo diferente (chute do modelo) não substitui nada
ouviu_outra = lambda a, b: _t([("bom", 11.76, 11.9), ("dia", 11.9, 12.1), ("Traz", 12.1, 12.3), ("uma", 12.3, 12.5)]) if a > 11 else []
outra = ed.segunda_escuta([dict(w) for w in principal], voz, ouviu_outra)
confere("2ª escuta: escuta muito diferente da 1ª não troca nada",
        [(w["w"], w["s"]) for w in outra] == [(w["w"], w["s"]) for w in principal])

# tentativa com a marca escrita de outro jeito (bateria 4, IMG 4954): "mas a Ryu" [pausa] "Mas a Rio acabou de colocar"
f = _t([("antes,", 21.14, 21.42), ("mas", 21.50, 21.70), ("a", 21.70, 22.00), ("Ryu", 22.00, 22.24),
        ("Mas", 22.79, 22.95), ("a", 22.95, 23.07), ("Rio", 23.07, 23.31), ("acabou", 23.31, 23.65), ("de", 23.65, 23.89),
        ("colocar", 23.89, 24.29)])
m, _ = ed.limpar_tentativas(f)
r = " ".join(w["w"] for w, x in zip(f, m) if x)
confere("recomeço com a marca escrita diferente ('mas a Ryu' / 'Mas a Rio acabou'): fica só o recomeço",
        r == "antes, Mas a Rio acabou de colocar", r)
f = _t([("tem", 1.0, 1.2), ("na", 1.2, 1.3), ("cor", 1.3, 1.5), ("preta,", 1.5, 1.9), ("tem", 2.4, 2.6),
        ("na", 2.6, 2.7), ("cor", 2.7, 2.9), ("prata", 2.9, 3.3), ("e", 3.3, 3.4), ("dourada.", 3.4, 3.9)])
m, _ = ed.limpar_tentativas(f)
confere("lista com cores parecidas ('preta,' / 'prata') fica inteira", all(m))
# palavra da borda: a 2ª escuta pega de novo um "Que" que já está fora do trecho (no mesmo tempo): não pode duplicar
principal = _t([("toa.", 78.16, 78.40), ("Que", 79.95, 80.09), ("ele", 80.10, 80.24), ("vive", 80.24, 80.58),
                ("esgotado,", 80.58, 81.16), ("inclusive", 81.20, 81.44)])
voz = [[78.0, 78.45], [80.05, 81.5]]
ouviu = lambda a, b: _t([("Que", 80.00, 80.10), ("ele", 80.10, 80.24), ("vive", 80.24, 80.58), ("esgotado,", 80.58, 81.16),
                         ("inclusive", 81.20, 81.44)]) if a > 79 else []
junto = ed.segunda_escuta([dict(w) for w in principal], voz, ouviu)
confere("2ª escuta: palavra da borda que já está na transcrição não entra duplicada",
        [w["w"] for w in junto] == [w["w"] for w in principal], [w["w"] for w in junto])

# 2ª escuta escreve "está" onde a 1ª escreveu "tá" (bateria 5, IMG 4553): "e o preço" [pausa] "E o preço tá tão bom"
principal = _t([("Black", 7.90, 8.10), ("Friday", 8.10, 8.52), ("e", 8.52, 8.82), ("o", 8.82, 8.90), ("preço", 8.90, 9.10),
                ("tá", 10.50, 10.98), ("tão", 10.98, 11.20), ("bom", 11.20, 11.42), ("que", 11.42, 11.56),
                ("os", 11.56, 11.68), ("estoques", 11.68, 12.06), ("já", 12.06, 12.22), ("estão", 12.22, 12.44),
                ("voando,", 12.44, 13.26)])
voz = [[7.8, 8.574], [8.795, 9.108], [10.497, 13.361]]
ouviu = lambda a, b: _t([("E", 10.50, 10.60), ("o", 10.60, 10.66), ("preço", 10.66, 10.90), ("está", 10.90, 11.00),
                         ("tão", 11.00, 11.20), ("bom", 11.20, 11.42), ("que", 11.42, 11.56), ("os", 11.56, 11.68),
                         ("estoques", 11.68, 12.06), ("já", 12.06, 12.22), ("estão", 12.22, 12.44),
                         ("voando.", 12.44, 13.26)]) if a > 10 else [dict(w) for w in principal if a - 0.05 <= (w["s"] + w["e"]) / 2 <= b + 0.05]
junto = ed.segunda_escuta([dict(w) for w in principal], voz, ouviu)
m, _ = ed.limpar_tentativas(junto)
r = " ".join(w["w"] for w, x in zip(junto, m) if x)
confere("2ª escuta com 'está' no lugar de 'tá': acha o recomeço 'E o preço' e fica só ele",
        r.startswith("Black Friday E o preço está tão bom") and r.count("preço") == 1, r)

# 2ª escuta que acha o recomeço mas escreve outra palavra errado (bateria 6, 38fd): "calorias, o" [pausa]
# "seu pacing." ouvido como "Calorias, o seu peso." -> entra "Calorias, o", e "pacing" continua "pacing"
principal = _t([("como", 37.17, 37.27), ("distância", 37.27, 37.57), ("percorrida,", 37.57, 38.03), ("calorias,", 38.91, 39.35), ("o", 39.40, 39.45), ("seu", 40.37, 40.93),
                ("pacing.", 40.93, 41.23), ("E", 41.51, 41.63), ("faz", 41.63, 41.77)])
voz = [[37.0, 38.064], [38.966, 39.467], [40.367, 41.179], [41.5, 42.0]]
ouviu = lambda a, b: (_t([("Calorias,", 40.37, 40.70), ("o", 40.70, 40.76), ("seu", 40.76, 40.93), ("peso.", 40.93, 41.18)])
                      if 40 < a < 41 else [dict(w) for w in principal if a - 0.05 <= (w["s"] + w["e"]) / 2 <= b + 0.05])
junto = ed.segunda_escuta([dict(w) for w in principal], voz, ouviu)
m, _ = ed.limpar_tentativas(junto)
r = " ".join(w["w"] for w, x in zip(junto, m) if x)
confere("2ª escuta acha 'Calorias, o' e não troca 'pacing' por 'peso'",
        r == "como distância percorrida, Calorias, o seu pacing. E faz", r)

# BATERIA 7 (64 erros com a voz dela): casos que falharam, com os tempos reais da transcrição
def _limpo(lista, voz=None, ouviu=None):
    ws = _t(lista)
    if ouviu:
        ws = ed.segunda_escuta(ws, voz, ouviu)
    m, _ = ed.limpar_tentativas(ws)
    return " ".join(w["w"] for w, x in zip(ws, m) if x)

def _e2(lista):
    return [dict(w, escuta2=True) if e else w for w, e in zip(_t([x[:3] for x in lista]), [len(x) > 3 for x in lista])]

r = _limpo([("marcado.", 17.94, 18.44), ("é", 18.70, 18.84), ("um", 18.84, 18.93), ("olhar", 18.93, 19.11), ("mais", 19.11, 19.34),
            ("aparente,", 19.34, 19.93), ("mais", 20.00, 20.14), ("aberto", 20.14, 20.68), ("e", 20.68, 21.14),
            ("olha", 21.14, 21.30), ("que", 21.30, 21.41), ("legal.", 21.41, 21.66), ("E", 23.74, 23.94), ("olha", 23.94, 24.10),
            ("que", 24.10, 24.22), ("legal,", 24.22, 24.48), ("ele", 24.68, 24.78), ("combina", 24.78, 25.20)])
confere("bateria 7: 'mais aberto e olha que legal.' [2 s] 'E olha que legal, ele combina' -> fica só a 2ª",
        r == "marcado. é um olhar mais aparente, mais aberto E olha que legal, ele combina", r)

def _sem_e2(ws):
    m, _ = ed.limpar_tentativas(ws)
    return " ".join(w["w"] for w, x in zip(ws, m) if x)

r = _sem_e2(_e2([("esgotado.", 37.46, 38.04), ("Então", 38.62, 38.74), ("eu", 38.74, 38.92), ("Então", 40.44, 40.66, 1),
                 ("vou", 40.66, 40.80), ("tentar", 40.80, 41.02), ("deixar", 41.02, 41.32), ("em", 41.32, 41.48), ("cima", 41.48, 41.64)]))
confere("bateria 7: 'Então eu' [1,5 s] 'Então vou tentar' (2ª escuta) -> sai 'Então eu'",
        r == "esgotado. Então vou tentar deixar em cima", r)
r = _sem_e2(_e2([("calorias,", 38.13, 38.53), ("o", 38.63, 38.65), ("seu", 38.65, 38.73), ("pacing,", 38.73, 39.03), ("e", 39.93, 40.01), ("faz", 40.01, 40.15), ("toda", 40.15, 40.31), ("a", 40.31, 41.29),
                 ("E", 40.78, 40.94, 1), ("faz", 40.94, 41.06, 1), ("toda", 41.06, 41.22, 1), ("gestão", 41.32, 41.60),
                 ("de", 41.60, 41.76), ("saúde", 41.76, 42.04)]))
confere("bateria 7: 'e faz toda a' + 'E faz toda gestão' (2ª escuta, sem pausa entre) -> sai a 1ª",
        r == "calorias, o seu pacing, E faz toda gestão de saúde", r)
r = _sem_e2(_e2([("rosto", 49.75, 49.89), ("mais", 49.89, 50.09), ("quadrado,", 50.09, 50.61), ("mais", 50.71, 51.43),
                 ("largo", 51.43, 51.83), ("e", 51.83, 52.15), ("mais", 52.15, 52.43), ("Mais", 52.49, 52.85, 1),
                 ("Largo", 52.85, 53.19), ("e", 53.15, 53.49), ("ele", 53.49, 53.61), ("conseguiu", 53.61, 54.17)]))
confere("bateria 7: 'mais largo e mais' + 'Mais Largo e ele conseguiu' -> sai a 1ª",
        r == "rosto mais quadrado, Mais Largo e ele conseguiu", r)
r = _sem_e2(_e2([("voando.", 10.72, 11.54), ("Então", 12.14, 12.58), ("não", 12.58, 12.78), ("deixa", 12.78, 13.04),
                 ("Então", 13.66, 13.80, 1), ("não", 13.80, 13.95, 1), ("deixe", 13.95, 14.10, 1), ("para", 14.10, 14.32),
                 ("depois,", 14.32, 14.56), ("porque", 14.72, 14.86), ("a", 14.86, 14.98),
                 ("campanha", 14.98, 15.34)]))
confere("bateria 7: 'Então não deixa' [0,6 s] 'Então não deixe para depois' -> sai a 1ª",
        r == "voando. Então não deixe para depois, porque a campanha", r)
# a 2ª escuta aceita "deixe" no lugar de "deixa" como a mesma fala
principal = _t([("voando.", 10.72, 11.54), ("Então", 12.14, 12.58), ("não", 12.58, 12.78), ("deixa", 12.78, 13.04),
                ("pra", 13.66, 14.32), ("depois,", 14.32, 14.56), ("porque", 14.72, 14.86), ("a", 14.86, 14.98)])
voz = [[10.0, 11.6], [12.507, 13.04], [13.661, 15.0]]
ouviu = lambda a, b: (_t([("Então", 13.66, 13.80), ("não", 13.80, 13.95), ("deixe", 13.95, 14.10), ("para", 14.10, 14.32),
                          ("depois,", 14.32, 14.56), ("porque", 14.72, 14.86), ("a", 14.86, 14.98)]) if a > 13.5
                      else [dict(w) for w in principal if a - 0.05 <= (w["s"] + w["e"]) / 2 <= b + 0.05])
r = _limpo([(w["w"], w["s"], w["e"]) for w in principal], voz, ouviu)
confere("bateria 7: 2ª escuta com 'deixe' x 'deixa' acha o recomeço e fica só ele",
        r.count("Então") == 1 and r.endswith("depois, porque a"), r)
r = _sem_e2(_e2([("Esse", 1.0, 1.2), ("aqui", 1.2, 1.4), ("é", 1.4, 1.5), ("falso,", 1.5, 1.9), ("falso", 2.3, 2.6, 1),
                 ("e", 2.6, 2.7), ("esse", 2.7, 2.9), ("original.", 2.9, 3.4)]))
confere("2ª escuta nunca tira 'falso' (repetição proposital)", r.count("falso") == 2, r)

# IMG 0007 (19/12), fala real dela do meio até o fim: a chamada "Se estiver aparecendo..." gravada 3 vezes. Sai a
# tentativa que parou ("se estiver aparecendo é porque ainda") E a 2ª completa ("...realmente está disponível.
# Aproveita."): fica só a última. Nada antes disso pode sair (a "Mas como o preço está muito baixo, tem..." já é regra antiga).
import re as _re
_IMG0007 = [{"w": m.group(1), "s": float(m.group(2)), "e": float(m.group(3)), "p": float(m.group(4))}
            for m in _re.finditer(r"(\S+?)\[([\d.]+)-([\d.]+)\|([\d.]+)\]", 'Tá[38.055-38.305|0.994] tão[38.305-38.585|0.999] barato[38.585-38.965|1.0] que[38.965-39.105|0.999] tem[39.105-39.225|1.0] gente[39.225-39.485|0.999] realmente[39.485-39.965|1.0] duvidando[39.965-40.845|0.999] que[40.845-41.125|0.984] seja[41.125-41.425|1.0] da[41.425-41.585|1.0] própria[41.585-41.965|1.0] marca,[41.965-42.265|1.0] mas[42.305-42.505|0.999] olha[42.505-42.865|0.996] isso[42.865-43.025|1.0] daqui.[43.025-43.285|0.992] É[73.22-73.7|0.812] o[73.7-73.84|0.989] acessório[73.84-74.28|0.873] perfeito[74.28-74.88|0.998] para[74.88-75.06|0.603] transformar[75.06-75.84|1.0] o[75.84-75.96|0.999] seu[75.96-76.12|0.999] look,[76.12-76.34|0.999] você[76.46-76.62|0.996] vai[76.62-76.9|1.0] com[76.9-77.12|0.974] certeza[77.12-77.52|1.0] se[77.52-77.78|1.0] sentir[77.78-78.08|0.999] poderosa.[78.08-78.9|1.0] Mas[80.66-81.14|0.998] como[81.14-81.36|0.986] o[81.36-81.46|1.0] preço[81.46-81.64|1.0] está[81.64-81.82|0.913] muito[81.82-82.22|1.0] baixo,[82.22-82.72|1.0] tem...[82.88-83.3|0.661] Mas[84.25-84.5|0.987] como[84.5-84.72|1.0] o[84.72-84.86|1.0] preço[84.86-85.02|1.0] está[85.02-85.22|1.0] muito[85.22-85.5|1.0] baixo[85.5-85.96|1.0] e[85.96-86.28|0.915] a[86.28-86.46|0.999] Saint[86.46-86.58|0.649] Germain[86.58-86.94|0.729] não[86.94-87.42|1.0] trabalha[87.42-87.88|1.0] com[87.88-88.02|1.0] estoque[88.02-88.52|0.936] alto,[88.52-88.96|0.999] ele[89.2-89.66|1.0] vive[89.66-90.18|1.0] esgotando.[90.18-90.78|1.0] Então[90.82-90.92|0.998] aproveita[90.92-91.4|0.821] e[91.4-91.5|0.319] vou[91.5-91.56|0.866] deixar[91.56-91.8|1.0] no[91.8-91.94|0.995] carrinho[91.94-92.22|0.998] laranja[92.22-92.6|0.81] em[92.6-92.74|0.953] cima[92.74-92.9|1.0] do[92.9-93.02|1.0] meu[93.02-93.16|1.0] nome.[93.16-93.4|1.0] Aliás,[93.628-94.168|0.913] eu[94.288-94.388|0.992] vou[94.388-94.488|1.0] tentar[94.488-94.828|0.999] deixar,[94.828-95.248|0.992] se[95.728-95.848|0.987] estiver[97.042-97.308|0.875] aparecendo[97.308-97.948|0.997] é[97.948-98.148|0.911] porque[98.148-98.408|0.99] ainda[98.408-98.848|0.996] Se[105.035-105.255|0.883] estiver[105.255-105.435|0.508] aparecendo[105.435-105.915|0.997] é[105.915-106.035|0.731] porque[106.035-106.215|0.994] realmente[106.215-106.655|0.985] está[106.655-106.975|0.895] disponível.[106.975-107.495|0.999] Aproveita.[107.775-108.215|0.996] Se[113.916-114.176|0.935] estiver[114.176-114.436|0.406] aparecendo[114.436-115.156|1.0] não[115.156-115.556|0.362] dá[115.556-115.756|0.942] bobeira,[115.756-116.236|0.999] já[116.356-116.496|0.999] aproveita[116.496-117.056|1.0] para[117.056-117.276|0.727] garantir[117.276-117.776|1.0] o[117.776-117.896|1.0] seu[117.896-118.096|1.0] enquanto[118.096-118.496|0.896] ainda[118.496-119.036|1.0] está[119.036-119.256|0.968] disponível.[119.256-119.876|1.0]')]
m7, rem7 = ed.limpar_tentativas([dict(w) for w in _IMG0007])
fica7 = " ".join(w["w"] for w, x in zip(_IMG0007, m7) if x)
confere("IMG 0007: das 3 chamadas 'Se estiver aparecendo' fica só a última",
        fica7.count("aparecendo") == 1 and fica7.endswith("Se estiver aparecendo não dá bobeira, já aproveita para garantir o seu enquanto ainda está disponível."), fica7)
confere("IMG 0007: o resto da fala fica inteiro (gancho do meio, 'poderosa', 'esgotando', 'em cima do meu nome')",
        all(x in fica7 for x in ("Tá tão barato que tem gente realmente duvidando", "se sentir poderosa.",
                                 "ele vive esgotando.", "em cima do meu nome.")), fica7)

# roteiro real inteiro (IMG 0008): a regra nova não pode tirar nada além do que já saía antes
caso = json.loads((AQUI / "casos" / "img0008_transcricao.json").read_text(encoding="utf-8"))
_, rem = ed.limpar_tentativas([dict(w) for w in caso["palavras"]], voz=caso.get("trechos_voz"))
novos = [r for r in rem if r["motivo"] == "recomeço do fim da fala"]
confere("vídeo real IMG 0008: a regra nova não tira nenhuma fala boa", not novos, novos)

print("\n" + ("TUDO OK" if not falhas else f"{len(falhas)} FALHA(S)"))
sys.exit(1 if falhas else 0)
