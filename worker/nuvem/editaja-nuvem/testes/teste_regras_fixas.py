"""REGRAS FIXAS do Eduardo (instruções do projeto). Se algum destes falhar, NÃO publicar.
- capa de 0.1 s no início; velocidade 1.1x; edição clean (sem zoom/animação, sem botões/cards/CTAs na tela);
- nunca cortar o fim das palavras (folga depois de cada fala); qualidade/resolução mantidas;
- headline curta, sem ponto final, com emoji de perigo quando tem "cuidado";
- sons fixos: "gota" (Bubble pop) em cada foto e "click" (mouse-click) quando falam "clica".
A última parte gera um vídeo de teste com o ffmpeg e confere o vídeo exportado de verdade (pula se não houver ffmpeg)."""
import os as _os, sys as _sys
if not _sys.flags.utf8_mode:          # Windows: força UTF-8 (acentos da transcrição e do plano)
    import subprocess as _sp
    raise SystemExit(_sp.call([_sys.executable, "-X", "utf8"] + _sys.argv))

import json, os, pathlib, re, shutil, subprocess, sys, tempfile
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


# ---- velocidade, capa, clean
confere("velocidade padrão 1.1x", ed.VELOCIDADE == 1.1)
TR = json.load(open(AQUI / "casos" / "img0008_transcricao.json", encoding="utf-8"))
pasta = tempfile.mkdtemp()
try:
    video = os.path.join(pasta, "bruto.mov")
    json.dump(TR, open(ed.paths(video)[0], "w"))
    with mock.patch.object(ed, "duration", lambda v: 179.375), mock.patch.object(ed, "detect_capa", lambda v: None), \
            mock.patch.object(ed, "detectar_surpresas", lambda v, f: []):
        ed.plan(video)
    P = json.load(open(ed.paths(video)[1]))
finally:
    shutil.rmtree(pasta, ignore_errors=True)
confere("plano sai em 1.1x", P["velocidade"] == 1.1)
confere("plano tem o campo da capa (0.1 s no começo)", "capa" in P)
confere("clean: sem zoom em nenhum trecho", all(t.get("zoom", 1.0) == 1.0 for t in P["trechos"]))
confere("clean: sem legenda corrida e sem imagens/cards por padrão", not P["legenda_corrida"] and P["sobreposicoes"] == [])
confere("surpresa/UAU na frente só quando pedido", P["surpresa_no_inicio"] is False)

# ---- nunca cortar o fim das palavras: cada trecho vai até depois da última palavra dele
palavras = TR["palavras"]
ok = True
for t in P["trechos"]:
    dentro = [w for w in palavras if w["s"] >= t["s"] - 0.01 and w["e"] <= t["e"] + 0.2 and w["s"] < t["e"]]
    if dentro and t.get("limite_fim") is None and t["e"] < dentro[-1]["e"] + 0.1:
        ok = False; print("   trecho curto:", t)
confere("folga de pelo menos 0,1 s depois da última palavra de cada trecho", ok)
confere("folga no fim do gancho/CTA nas versões", M.FOLGA_FIM >= 0.12 and M.FOLGA_INI >= 0.05)

# ---- headline
confere("headline nunca termina com ponto final", M._sem_ponto("Olha esse preço.") == "Olha esse preço")
confere("'cuidado' na headline -> emoji de perigo", ed.emoji_da_headline("Cuidado com esse sérum falso") in ("⚠️", "🚨"))
confere("'não compre' na headline -> 🚨", ed.emoji_da_headline("Não compre antes de ver isso") == "🚨")
confere("headline sem alerta não ganha emoji", ed.emoji_da_headline("Olha esse óculos lindo") is None)
hl = M._headline_heuristica("Me desculpa quem comprou antes, mas agora esse que é um dos modelinhos mais vendidos de "
                            "óculos da Saint Germain acabou de entrar num preço que você vai cair para trás")
confere(f"headline automática curta e sem ponto: '{hl}'", 2 <= len(hl.split()) <= 8 and not hl.endswith("."))

# ---- nada de botões, cards, CTAs na tela ou animações extras
src = (PACOTE / "editor" / "editor.py").read_text(encoding="utf-8")
render_src = src[src.index("def render("):src.index("def versao_pc(")]
confere("render não desenha botão/card/'clique aqui'/'loja oficial'",
        not re.search(r"clique aqui|loja oficial|bot[aã]o|carrinho laranja", render_src, re.I))
confere("fotos entram secas (sem animação), a não ser que o plano peça", 'data.get("animacoes")' in render_src)

# ---- sons fixos da pasta Sons
sons = PACOTE / "editor" / "sons"
confere("som 'gota' (Bubble pop) e 'click' (mouse-click) estão no pacote",
        (sons / "gota.wav").exists() and (sons / "click.wav").exists())
confere("foto apontada toca o 'gota'", '"som": "gota"' in (PACOTE / "modal_app.py").read_text(encoding="utf-8"))
confere("falou 'clica' -> toca o 'click'", 'snd_path("click")' in render_src and 'startswith("clic")' in render_src)

# ---- vídeo de verdade (ffmpeg): capa 0.1 s, 1.1x, resolução, título com emoji
def _ffmpeg_ok():
    """ffmpeg instalado E respondendo (num PC o ffmpeg travava até no -version e o teste ficava preso)."""
    if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
        return False
    try:
        return subprocess.run(["ffmpeg", "-version"], capture_output=True, timeout=15).returncode == 0
    except Exception:          # noqa: BLE001
        return False


if _ffmpeg_ok():
    pasta = tempfile.mkdtemp()
    try:
        video = os.path.join(pasta, "bruto.mp4")
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=size=1080x1920:rate=30:duration=8",
                        "-f", "lavfi", "-i", "sine=frequency=300:sample_rate=48000:duration=8",
                        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", video],
                       check=True, timeout=120)
        plano = {"capa": {"s": 5.0, "e": 5.1}, "velocidade": 1.1, "proteger_silabas": False, "reduzir_ruido": False,
                 "trechos": [{"s": 1.0, "e": 3.0, "texto": "a", "zoom": 1.0}, {"s": 4.0, "e": 6.0, "texto": "b", "zoom": 1.0}],
                 "titulo": {"texto": "Cuidado com o falso", "ate": 2.0, "ativo": True}, "sobreposicoes": [],
                 "legenda_corrida": False, "click_na_fala": False}
        json.dump(plano, open(ed.paths(video)[1], "w"))
        saida = os.path.join(pasta, "saida.mp4")
        with mock.patch.object(ed, "versao_pc", lambda *a, **k: None):
            ed.render(video, saida)
        info = json.loads(subprocess.run(["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", saida],
                                         capture_output=True, text=True).stdout)
        v = next(s for s in info["streams"] if s["codec_type"] == "video")
        dur = float(info["format"]["duration"])
        esperado = 0.1 + 4.0 / 1.1
        confere(f"vídeo final: resolução 1080x1920 ({v['width']}x{v['height']})", (v["width"], v["height"]) == (1080, 1920))
        confere(f"vídeo final: capa 0,1 s + trechos em 1.1x = {esperado:.2f} s (saiu {dur:.2f} s)", abs(dur - esperado) < 0.15)
        confere("vídeo final: qualidade alta (crf 16, teto 16M)", '"-crf", "16"' in render_src and '"16M"' in render_src)
    except Exception as e:      # noqa: BLE001
        confere(f"render de teste rodou ({e})", False)
    finally:
        shutil.rmtree(pasta, ignore_errors=True)
else:
    print("(ffmpeg ausente ou sem responder nesta máquina: teste do vídeo de verdade pulado; ele roda no Modal/servidor)")

print("\n" + ("TUDO OK" if not falhas else f"{len(falhas)} FALHA(S)"))
sys.exit(1 if falhas else 0)
