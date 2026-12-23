#!/usr/bin/env python3
"""Editor automático de vídeos TikTok.

Etapas:
  1) transcribe  -> <nome>.transcricao.json  (palavras com tempo; whisper.cpp + modelos/ggml-small-q5_1.bin)
  2) plan        -> <nome>.plano.json        (trechos mantidos: corta respiros e tentativas repetidas)
  3) (Claude edita o plano: título, imagens, avaliações, zooms extras)
  4) render      -> <nome>_editado.mp4

Uso:
  python3 -I editor.py transcribe bruto.mp4 [--model caminho/ggml.bin]
  python3 -I editor.py plan bruto.mp4 [--sem-transcricao]
  python3 -I editor.py render bruto.mp4 [--saida final.mp4]
"""
import argparse, json, os, re, subprocess, sys, unicodedata, difflib

HERE = os.path.dirname(os.path.abspath(__file__))
W, H = 1080, 1920
VELOCIDADE = 1.1  # padrão do Eduardo: todo vídeo sai acelerado 1.1x
FONT_CANDIDATES = [
    os.path.join(HERE, "fontes", "InterDisplay-Bold.otf"),
    "/usr/share/fonts/opentype/inter/InterDisplay-Bold.otf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
]

# ---------------------------------------------------------------- utilidades
def run(cmd):
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        sys.stderr.write(r.stderr[-4000:])
        raise SystemExit(f"falhou: {cmd[0]}")
    return r

def duration(path):
    r = run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path])
    return float(r.stdout.strip())

# ---------------------------------------------------------------- QUALIDADE + SÍLABAS (regras fixas do Eduardo, 2026-11-12)
TONEMAP_HDR = ("zscale=t=linear:npl=203,format=gbrpf32le,zscale=p=bt709,tonemap=mobius:param=0.3:desat=0,"
               "zscale=t=bt709:m=bt709:r=tv,format=yuv420p,")

def is_hdr(path):
    """iPhone grava em HDR (HLG/PQ, 10 bits). Sem tonemap o vídeo sai lavado/sem saturação."""
    r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                        "stream=color_transfer", "-of", "csv=p=0", path], capture_output=True, text=True)
    return r.stdout.strip() in ("arib-std-b67", "smpte2084")

_SIL_CACHE = {}
def silences(path, noise_db=-42, min_sil=0.12):
    if path not in _SIL_CACHE:
        r = subprocess.run(["ffmpeg", "-i", path, "-af", f"silencedetect=n={noise_db}dB:d={min_sil}",
                            "-f", "null", "-"], capture_output=True, text=True)
        st = [float(x) for x in re.findall(r"silence_start: ([\d.]+)", r.stderr)]
        en = [float(x) for x in re.findall(r"silence_end: ([\d.]+)", r.stderr)]
        en += [duration(path)] * (len(st) - len(en))
        _SIL_CACHE[path] = list(zip(st, en))
    return _SIL_CACHE[path]

def _env_db(src, s, e, hop=0.01):
    import numpy as np
    raw = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{max(0, s):.3f}", "-t", f"{e - max(0, s):.3f}", "-i", src,
                          "-ac", "1", "-ar", "16000", "-f", "f32le", "-"], capture_output=True).stdout
    a = np.frombuffer(raw, np.float32); n = int(16000 * hop)
    return [20 * np.log10(np.sqrt((a[j:j + n] ** 2).mean()) + 1e-9) for j in range(0, len(a) - n + 1, n)]

def proteger_silabas(trechos, video, quieto_db=-45, quieto_dur=0.06, max_fim=0.8, folga=0.06, ultimo_extra=0.3):
    """REGRA FIXA: NUNCA cortar o fim de sílaba/frase. Para cada corte, procura (no áudio, a cada 10 ms)
    o primeiro trecho realmente quieto (< -45 dB por 60 ms) a partir do ponto de corte e só corta ali.
    Se não houver quieto em 0.8 s, corta no ponto de menor energia (vale entre palavras).
    Não invade o trecho seguinte da mesma fonte. O último trecho ganha +0.3 s de respiro."""
    hop = 0.01; k = int(quieto_dur / hop); out = []
    for i, sg in enumerate(trechos):
        src = sg.get("fonte", video); sg = dict(sg)
        nxt = next((t["s"] for t in trechos[i + 1:] if t.get("fonte", video) == src and t["s"] >= sg["e"]), None)
        lim = sg["e"] + max_fim if nxt is None else min(sg["e"] + max_fim, nxt - 0.02)
        if sg.get("limite_fim") is not None:   # depois vem uma tentativa apagada: não deixar ela voltar
            lim = max(sg["e"], min(lim, sg["limite_fim"]))
        e0 = sg["e"] - 0.05
        db = _env_db(src, e0, lim)
        cut = None
        for j in range(len(db) - k + 1):
            if all(x < quieto_db for x in db[j:j + k]):
                cut = e0 + j * hop + folga; break
        if cut is None and db:
            j = min(range(len(db)), key=lambda q: db[q]); cut = e0 + j * hop
        novo = max(sg["e"], min(cut if cut else sg["e"], lim))
        if i == len(trechos) - 1:
            novo = min(novo + ultimo_extra, lim if nxt is not None else novo + ultimo_extra)
        sg["e"] = round(novo, 3)
        # início: recua até o silêncio antes da 1ª sílaba (máx. 0.2 s)
        prv = max([t["e"] for t in out if t.get("fonte", video) == src and t["e"] <= sg["s"]], default=0.0)
        s0 = max(prv, sg["s"] - 0.2)
        if sg.get("limite_ini") is not None:
            s0 = max(s0, min(sg["s"], sg["limite_ini"]))
        db = _env_db(src, s0, sg["s"] + 0.01)
        ini = sg["s"]
        for j in range(len(db) - 1, k - 2, -1):
            if all(x < quieto_db for x in db[max(0, j - k + 1):j + 1]):
                ini = s0 + (j + 1) * hop - 0.03; break
        else:
            ini = s0 if db else sg["s"]
        sg["s"] = round(max(prv + 0.02 if prv else 0.0, min(sg["s"], ini)), 3)
        out.append(sg)
    return out

# ---------------------------------------------------------------- EMOJI NA HEADLINE (regra do Eduardo, 2026-11-12)
EMOJI_FONT = "/usr/share/fonts/truetype/noto/NotoColorEmoji.ttf"
# palavra de alerta falada/escrita -> emoji de perigo ao lado da headline (varie entre eles de vídeo pra vídeo)
EMOJIS_ALERTA = {"cuidado": "⚠️", "atencao": "🚨", "perigo": "🚨", "alerta": "🚨", "golpe": "🚫", "falso": "❌", "fake": "❌"}

def emoji_da_headline(texto):
    t = norm(texto.replace(" ", ""))
    if t.startswith("naocompre") or "naocompre" in t:   # "não compre..." (exemplo do Eduardo: 🚨)
        return "🚨"
    for w in texto.split():
        n = norm(w)
        for k, e in EMOJIS_ALERTA.items():
            if n.startswith(k):
                return e
    return None

def titulo_png(texto, emoji, font_path, tamanho, out_png, max_chars=22):
    """Desenha a headline (branca, contorno preto) com o emoji COLORIDO ao lado (fim da última linha)."""
    from PIL import Image, ImageDraw, ImageFont
    f = ImageFont.truetype(font_path, tamanho)
    lines = wrap(texto, max_chars).split("\n")
    ef = ImageFont.truetype(EMOJI_FONT, 109)
    em = None
    if emoji:
        tmp = Image.new("RGBA", (160, 160), (0, 0, 0, 0))
        ImageDraw.Draw(tmp).text((10, 10), emoji, font=ef, embedded_color=True)
        em = tmp.crop(tmp.getbbox()); es = int(tamanho * 1.05)
        em = em.resize((int(em.width * es / em.height), es), Image.LANCZOS)
    pad, gap, lh = 20, 14, int(tamanho * 1.25)
    widths = [f.getbbox(l, stroke_width=3)[2] for l in lines]
    if em: widths[-1] += gap + em.width
    Wd = max(widths) + 2 * pad; Hd = lh * len(lines) + 2 * pad
    img = Image.new("RGBA", (Wd, Hd), (0, 0, 0, 0)); d = ImageDraw.Draw(img)
    for i, l in enumerate(lines):
        x = (Wd - widths[i]) // 2; y = pad + i * lh
        d.text((x + 2, y + 3), l, font=f, fill=(0, 0, 0, 120))          # sombra
        d.text((x, y), l, font=f, fill="white", stroke_width=3, stroke_fill=(0, 0, 0, 155))
        if em and i == len(lines) - 1:
            lw = f.getbbox(l, stroke_width=3)[2]
            img.alpha_composite(em, (x + lw + gap, y + (tamanho - es) // 2 + int(tamanho * 0.12)))
    img.save(out_png)
    return Wd

def paths(video):
    base = os.path.splitext(video)[0]
    return base + ".transcricao.json", base + ".plano.json", base + "_editado.mp4"

def norm(word):
    w = unicodedata.normalize("NFD", word.lower())
    w = "".join(c for c in w if unicodedata.category(c) != "Mn")
    return re.sub(r"[^a-z0-9]", "", w)

# ---------------------------------------------------------------- 1) transcrição
MODEL_PATH = os.path.join(HERE, "modelos", "ggml-small-q5_1.bin")

def voiced_chunks(wav, noise_db=-35, min_sil=0.25, min_len=0.15):
    """Trechos com voz pelo silencedetect (tempos precisos; o whisper.cpp erra os tempos por palavra)."""
    r = subprocess.run(["ffmpeg", "-i", wav, "-af", f"silencedetect=n={noise_db}dB:d={min_sil}",
                        "-f", "null", "-"], capture_output=True, text=True)
    starts = [float(x) for x in re.findall(r"silence_start: ([\d.]+)", r.stderr)]
    ends = [float(x) for x in re.findall(r"silence_end: ([\d.]+)", r.stderr)]
    total = duration(wav)
    out, cur = [], 0.0
    for s, e in zip(starts, ends + [total] * (len(starts) - len(ends))):
        if s - cur >= min_len:
            out.append([cur, s])
        cur = e
    if total - cur >= min_len:
        out.append([cur, total])
    return out

WHISPER_MODELO = os.environ.get("WHISPER_MODELO", "large-v3-turbo")   # faster-whisper (bem melhor no português que o small)
WHISPER_PASTA = os.environ.get("WHISPER_PASTA", "/modelos")
PROMPT_PT = ("Vídeo de TikTok falado em português do Brasil, com pontuação e acentuação corretas. "
             "Transcreva exatamente o que foi dito, inclusive frases repetidas e recomeços. "
             "Palavras comuns: precinho, carrinho laranja, TikTok Shop, Black Friday, frete grátis, cupom, presentaço.")

# Frases que o Whisper INVENTA em silêncio/ruído (créditos de legenda, despedidas de YouTube). Nunca são fala real
# do vídeo: saem da transcrição e nunca viram gancho/CTA.
VOCABULARIO = "precinho, carrinho laranja, TikTok Shop, Black Friday, frete grátis, cupom, presentaço"
ALUCINACOES = re.compile(
    r"legenda|transcri|amara\.org|inscrev|obrigad[oa] por assistir|ativ[ae] o sininho|deixe? (o )?(seu )?like|"
    r"at[eé] a pr[oó]xima|at[eé] o pr[oó]ximo v[ií]deo|tchau,? tchau|^\W*(m[uú]sica|aplausos|risos)\W*$", re.I)

def _janelas(chunks, max_len=24.0):
    """Junta os trechos com voz em janelas de até ~24 s, quebrando nas pausas. Janela curta = o Whisper
    não 'pula' frase repetida (recomeço) e o tempo de cada palavra fica preciso."""
    out = []
    for s, e in chunks:
        if out and e - out[-1][0] <= max_len and s - out[-1][1] < 3.0:
            out[-1][1] = e
        else:
            out.append([s, e])
    return out

def _corrigir_texto(t, dicas=()):
    """Correções leves de transcrição: espaços, nomes de produto com a grafia certa."""
    t = re.sub(r"\s+", " ", t).strip()
    t = re.sub(r"\s+([,.!?…])", r"\1", t)
    for d in dicas or ():
        if len((d or "").strip()) >= 3:
            t = _trocar_sem_acento(t, d.strip())
    return t

def norm_txt(t):
    t = unicodedata.normalize("NFD", t.lower())
    return "".join(c for c in t if unicodedata.category(c) != "Mn")

def _trocar_sem_acento(t, nome):
    """Troca 'serum facial'/'Sérum Facil' etc. pela grafia cadastrada do produto (ignora acento/maiúscula)."""
    alvo = norm(nome.replace(" ", "")); ws = t.split(" "); n = len(nome.split())
    if not alvo or n > 4:
        return t
    i = 0; out = []
    while i < len(ws):
        trecho = ws[i:i + n]
        if len(trecho) == n and norm("".join(trecho)) == alvo:
            fim = re.search(r"[,.!?…]+$", trecho[-1]); out.append(nome + (fim.group(0) if fim else "")); i += n
        else:
            out.append(ws[i]); i += 1
    return " ".join(out)

def transcribe(video, model=None, dicas=None):
    """Acha os trechos com voz pelo áudio e transcreve com o Whisper (faster-whisper large-v3-turbo, português fixo,
    tempo por palavra). Saída: "palavras" (tempo real de cada palavra), "frases" (frases completas, quebradas na
    pontuação e nas pausas) e "trechos_voz" (onde tem voz, pelo áudio). Sem faster-whisper, usa o whisper.cpp antigo."""
    try:
        import faster_whisper  # noqa: F401
    except ImportError:
        return _transcribe_cpp(video, model)
    import tempfile, wave
    import numpy as np
    from faster_whisper import WhisperModel
    tr_path, _, _ = paths(video)
    wav = tempfile.mktemp(suffix=".wav")
    run(["ffmpeg", "-y", "-i", video, "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", wav])
    chunks = voiced_chunks(wav, noise_db=-38, min_sil=0.2)
    with wave.open(wav) as wf:
        audio = np.frombuffer(wf.readframes(wf.getnframes()), dtype=np.int16).astype(np.float32) / 32768
    os.remove(wav)
    dicas = [d for d in (dicas or []) if d]
    prompt = PROMPT_PT + (" Produtos e nomes citados: " + ", ".join(dicas) + "." if dicas else "")
    m = WhisperModel(model or WHISPER_MODELO, device="cpu", compute_type="int8",
                     download_root=WHISPER_PASTA if os.path.isdir(WHISPER_PASTA) else None,
                     cpu_threads=os.cpu_count() or 4)
    try:   # mesma entrada = mesma transcrição: o "plano B" do Whisper (temperatura > 0) sorteia palavras; com a semente
        import ctranslate2   # fixa, rodar o mesmo vídeo duas vezes dá o MESMO corte (a bateria mostrou cortes mudando)
        ctranslate2.set_random_seed(1234)
    except Exception:
        pass
    words = []
    for s, e in _janelas(chunks):
        s0 = max(0.0, s - 0.15)
        a = audio[int(s0 * 16000): int((e + 0.25) * 16000)]
        segs, _ = m.transcribe(a, language="pt", task="transcribe", beam_size=5, word_timestamps=True,
                               condition_on_previous_text=False, initial_prompt=prompt, vad_filter=False,
                               hotwords=", ".join(dicas) if dicas else None, temperature=[0.0, 0.2, 0.4])
        for sg in segs:
            if sg.no_speech_prob > 0.8 and sg.avg_logprob < -1.0:
                continue
            ps = [w.probability for w in (sg.words or [])]
            if ALUCINACOES.search(sg.text or "") and len((sg.text or "").split()) <= 8:
                continue   # "Legendas por...", "Até a próxima!" inventado no silêncio
            if ps and sum(ps) / len(ps) < 0.35:
                continue   # segmento quase todo "chutado" pelo modelo
            for w in sg.words or []:
                txt = w.word.strip()
                if not txt or re.fullmatch(r"[\[\(].*[\]\)]", txt):
                    continue
                words.append({"s": round(float(s0 + w.start), 3), "e": round(float(s0 + w.end), 3), "w": txt,
                              "p": round(float(w.probability), 3)})
    words = _ajustar_ao_audio(words, chunks)

    def ouvir(a, b):
        """Transcreve SÓ o trecho [a, b] (sem o resto da fala em volta)."""
        s0 = max(0.0, a - 0.1)
        trecho = audio[int(s0 * 16000): int((b + 0.15) * 16000)]
        try:
            import ctranslate2
            ctranslate2.set_random_seed(1234)
        except Exception:
            pass
        segs2, _ = m.transcribe(trecho, language="pt", task="transcribe", beam_size=5, word_timestamps=True,
                                condition_on_previous_text=False, initial_prompt=prompt, vad_filter=False,
                                hotwords=", ".join(dicas) if dicas else None, temperature=[0.0, 0.2])
        out = []
        for sg in segs2:
            if ALUCINACOES.search(sg.text or "") or (sg.no_speech_prob > 0.6 and sg.avg_logprob < -0.8):
                continue
            for w in sg.words or []:
                txt = w.word.strip()
                if txt and not re.fullmatch(r"[\[\(].*[\]\)]", txt) and w.probability >= 0.3:
                    out.append({"s": round(float(s0 + w.start), 3), "e": round(float(s0 + w.end), 3), "w": txt,
                                "p": round(float(w.probability), 3)})
        return out
    log_escuta = []
    words = segunda_escuta(words, chunks, ouvir, log=log_escuta)
    # nome do produto com a grafia certa (palavra a palavra, ex.: "serum" -> "Sérum")
    for d in dicas:
        if len(d.split()) == 1 and len(d) >= 4:
            for w in words:
                core = re.sub(r"[,.!?…]+$", "", w["w"])
                if norm(core) == norm(d) and core != d:
                    w["w"] = d + w["w"][len(core):]
    frases = frases_das_palavras(words)
    json.dump({"frases": frases, "palavras": words, "trechos_voz": [[round(a, 3), round(b, 3)] for a, b in chunks],
               "escuta2": log_escuta,
               "modelo": f"faster-whisper {model or WHISPER_MODELO}", "versao": 3},
              open(tr_path, "w"), ensure_ascii=False, indent=1)
    print(f"{len(frases)} frases, {len(words)} palavras -> {tr_path}")

def _esticada(w):
    """Palavra que durou bem mais do que o tamanho dela pede ("o" com 0,57 s): o Whisper esticou a palavra por cima
    de fala que ele não escreveu (na bateria de áudio, era o recomeço "mas também" escondido dentro do "tem")."""
    letras = len(norm(w["w"]))
    esperado = 0.12 + 0.07 * max(1, letras)
    dur = w["e"] - w["s"]
    return dur > 1.5 * esperado and dur - esperado > 0.2


def _parecida(a, b):
    """Mesma palavra, ou escrita diferente pela transcrição ("deixa"/"deixe", "Ryu"/"Rio")."""
    if a == b or _ESCRITA.get(a, a) == _ESCRITA.get(b, b):
        return True
    return len(a) >= 3 and len(b) >= 3 and a[0] == b[0] and \
        difflib.SequenceMatcher(None, _som(a), _som(b)).ratio() >= 0.75


def _falada(w):
    """Palavra normalizada com a forma escrita aberta ("tá" -> "esta", "pra" -> "para")."""
    t = norm(w)
    return _ESCRITA.get(t, t)


def segunda_escuta(words, chunks, ouvir, janela=10.0, log=None):
    """O Whisper "limpa" repetição: quando a pessoa fala "isso porque... isso porque a lente", ele muitas vezes
    escreve "isso porque" UMA vez só (achado na bateria de áudio de 18/12: em 24 de 40 erros inseridos com a voz real
    da Natana o pedaço repetido não aparecia na transcrição, e aí nenhuma regra de corte consegue tirá-lo).
    O que a 3ª rodada mostrou: ele escreve a TENTATIVA (o pedaço que fica pendurado antes da pausa) e "engole" o
    recomeço, esticando a 1ª palavra depois da pausa por cima dele ("mas também" [pausa] "tem" de 0,55 s).
    Por isso o trecho de voz é ouvido de novo SOZINHO (sem a frase do lado, ele não tem o que "juntar") quando:
    a fala antes dele ficou pendurada (sem ponto final), ou ele tem tempo sem palavra, ou começa com palavra esticada.
    Se a 2ª escuta tem palavras a mais que repetem a fala de perto (até 10 s antes ou depois), o trecho passa a usar
    as palavras e os tempos da 2ª escuta: é o recomeço que tinha sumido, e as regras de "fica só a última" tiram a
    tentativa. Palavra a mais que não repete nada por perto não entra (evita invenção do Whisper)."""
    words = sorted(words, key=lambda w: w["s"])
    novos_total = []
    for a, b in chunks:
        if b - a < 0.3:
            continue
        dentro = [w for w in words if a - 0.05 <= (w["s"] + w["e"]) / 2 <= b + 0.05]
        coberto = sum(max(0.0, min(b, w["e"]) - max(a, w["s"])) for w in dentro)
        antes = [w for w in words if w["e"] <= a + 0.05 and (w["s"] + w["e"]) / 2 < a - 0.05]
        pendurada = bool(antes) and a - antes[-1]["e"] <= 3.0 and a - antes[-1]["e"] >= 0.15 \
            and not re.search(r"[.?!…]$", antes[-1]["w"])
        # palavra esticada em qualquer lugar do trecho: no fim ela engole o começo da frase seguinte ("...formato de
        # rosto." esticado por cima de "O meu rosto", IMG 0007 de 19/12)
        esticada = any(_esticada(w) for w in dentro)
        if (b - a) - coberto < 0.35 and not pendurada and not esticada:
            continue
        try:
            ws2 = ouvir(a, b)
        except Exception as e:     # a 2ª escuta é um reforço: se falhar, fica a transcrição normal
            print("2ª escuta falhou:", e)
            continue
        fora = [w for w in words if not (a - 0.05 <= (w["s"] + w["e"]) / 2 <= b + 0.05)]

        def _repetida(w):    # palavra que a 2ª escuta pegou da borda e que já está fora do trecho, no mesmo tempo
            return any(norm(x["w"]) == norm(w["w"]) and min(x["e"], w["e"]) - max(x["s"], w["s"])
                       > 0.3 * min(x["e"] - x["s"], w["e"] - w["s"]) for x in fora)
        ws2 = [w for w in ws2 if norm(w["w"]) and a - 0.05 <= (w["s"] + w["e"]) / 2 <= b + 0.05 and not _repetida(w)]
        t1 = [_falada(w["w"]) for w in dentro]     # "tá" = "está", "pra" = "para": a 2ª escuta escreve diferente
        t2 = [_falada(w["w"]) for w in ws2]
        if log is not None:     # registro para conferir depois (fica no json da transcrição)
            log.append({"trecho": [round(a, 2), round(b, 2)], "antes": " ".join(w["w"] for w in dentro),
                        "ouviu": " ".join(w["w"] for w in ws2), "entrou": False})
        sm = difflib.SequenceMatcher(None, t1, t2, autojunk=False)
        extras = []
        for op, i1, i2, j1, j2 in sm.get_opcodes():
            if op == "insert" or (op == "replace" and j2 - j1 > i2 - i1):
                extras.append([w for w in ws2[j1:j2] if norm(w["w"])])
        if not dentro:
            extras = [[w for w in ws2 if norm(w["w"])]]
        aceitos = []
        for ex in extras:
            if not ex or (len(ex) == 1 and len(norm(ex[0]["w"])) < 4):
                continue     # 1 palavrinha a mais ("que", "e") é variação do Whisper, não recomeço
            perto = [_falada(x["w"]) for x in words
                     if ex[0]["s"] - janela <= x["s"] <= ex[-1]["e"] + janela and norm(x["w"])]
            te = [_falada(w["w"]) for w in ex]
            if _cobertura(te, perto) >= 0.8 or (len(te) >= 3 and sum(any(_parecida(t, u) for u in perto) for t in te) == len(te)):
                aceitos += ex
        if not aceitos:
            continue
        cobertura_igual = sum(i2 - i1 for op, i1, i2, j1, j2 in sm.get_opcodes() if op == "equal")
        if dentro and cobertura_igual < 0.5 * len(dentro):
            continue                          # 2ª escuta muito diferente da 1ª: não confia
        for w in aceitos:
            w["escuta2"] = True
        if log is not None:
            log[-1]["entrou"] = True
        # o trecho fica: palavras iguais e o recomeço achado com o tempo da 2ª escuta; o resto, como a 1ª escreveu
        # ("Calorias, o seu peso." da 2ª escuta: entra "Calorias, o", mas "pacing" continua "pacing")
        aceitos_ids = {id(w) for w in aceitos}
        novo = []
        for op, i1, i2, j1, j2 in sm.get_opcodes():
            if op == "equal":
                novo += ws2[j1:j2]
            elif op == "delete":
                novo += dentro[i1:i2]
            elif op == "insert":
                novo += [w for w in ws2[j1:j2] if id(w) in aceitos_ids]
            elif any(id(w) in aceitos_ids for w in ws2[j1:j2]):
                novo += ws2[j1:j2]
            else:
                novo += dentro[i1:i2]
        ids = {id(w) for w in dentro}
        words = sorted([w for w in words if id(w) not in ids] + novo, key=lambda w: w["s"])
        novos_total += aceitos
    if novos_total:
        print(f"2ª escuta: {len(novos_total)} palavras que a transcrição tinha juntado:",
              " ".join(w["w"] for w in novos_total))
    return words


def _ajustar_ao_audio(words, chunks, max_dur=1.0):
    """O Whisper às vezes 'estica' uma palavra por cima de um silêncio ou de uma tentativa abandonada
    (ex.: "Quer" indo de 19,9 s a 23,4 s). Palavra longa demais é grudada na fala MAIS PRÓXIMA (a palavra
    seguinte ou a anterior) e encaixada no trecho de voz dela. Assim o corte não puxa silêncio nem pedaço
    errado, e a palavra continua na frase certa ("Quer presentear o seu marido?")."""
    def trecho(t):
        best = None
        for a, b in chunks:
            if a - 0.05 <= t <= b + 0.05:
                return a, b
            if b < t:
                best = (a, b)
        return best
    for i, w in enumerate(words):
        if w["e"] - w["s"] <= max_dur:
            continue
        prox = words[i + 1] if i + 1 < len(words) else None
        ant = words[i - 1] if i > 0 else None
        gap_prox = prox["s"] - w["e"] if prox else 99
        gap_ant = w["s"] - ant["e"] if ant else 99
        if prox and gap_prox <= gap_ant:
            c = trecho(prox["s"])
            ini = min(c[0], prox["s"] - 0.25) if c else prox["s"] - 0.4
            w["s"] = round(max(w["s"], ini), 3)
            w["e"] = round(max(w["s"] + 0.15, min(w["e"], prox["s"])), 3)
        elif ant:
            c = trecho(ant["e"])
            fim = max(c[1] + 0.1, ant["e"] + 0.25) if c else ant["e"] + 0.4
            w["e"] = round(min(w["e"], fim), 3)
            w["s"] = round(min(max(w["s"], ant["e"]), w["e"] - 0.15), 3)
    return words

def frases_das_palavras(words, pausa=0.45, max_palavras=40):
    """Frases completas: termina em . ? ! ou numa pausa longa. Vírgula/pausa curta não quebram a frase."""
    out, cur = [], []
    for i, w in enumerate(words):
        if cur and (w["s"] - cur[-1]["e"] >= pausa or len(cur) >= max_palavras):
            out.append(cur); cur = []
        cur.append(w)
        if re.search(r"[.?!…]$", w["w"]):
            out.append(cur); cur = []
    if cur:
        out.append(cur)
    cap = lambda t: t[:1].upper() + t[1:]
    return [{"s": p[0]["s"], "e": p[-1]["e"], "texto": cap(_corrigir_texto(" ".join(x["w"] for x in p)))} for p in out]

def _transcribe_cpp(video, model=None):
    """Versão antiga (whisper.cpp small). Só usada se o faster-whisper não estiver instalado."""
    import tempfile
    import numpy as np
    from pywhispercpp.model import Model
    tr_path, _, _ = paths(video)
    wav = tempfile.mktemp(suffix=".wav")
    run(["ffmpeg", "-y", "-i", video, "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", wav])
    chunks = voiced_chunks(wav)
    import wave
    with wave.open(wav) as wf:
        audio = np.frombuffer(wf.readframes(wf.getnframes()), dtype=np.int16).astype(np.float32) / 32768
    os.remove(wav)
    m = Model(model or MODEL_PATH, n_threads=os.cpu_count() or 4, redirect_whispercpp_logs_to=None)
    frases, words = [], []
    for s, e in chunks:
        a = audio[int(max(0, s - 0.1) * 16000): int((e + 0.1) * 16000)]
        if len(a) < 16000:  # whisper precisa de >= 1s
            a = np.concatenate([a, np.zeros(16000 - len(a), np.float32)])
        txt = " ".join(seg.text.strip() for seg in m.transcribe(a, language="pt", no_context=True,
                                                               print_progress=False)).strip()
        txt = re.sub(r"\[.*?\]|\(.*?\)", "", txt).strip()
        if not txt:
            continue
        frases.append({"s": round(s, 3), "e": round(e, 3), "texto": txt})
        ws = txt.split(); step = (e - s) / len(ws)
        for k, w in enumerate(ws):
            words.append({"s": round(s + k * step, 3), "e": round(s + (k + 1) * step, 3), "w": w})
    json.dump({"frases": frases, "palavras": words}, open(tr_path, "w"), ensure_ascii=False, indent=1)
    print(f"{len(frases)} frases, {len(words)} palavras -> {tr_path}")

# ---------------------------------------------------------------- 2) plano de cortes
def silence_segments(video, noise_db=-35, min_sil=0.30):
    """Fallback sem transcrição: trechos com voz, segundo o silencedetect."""
    r = subprocess.run(["ffmpeg", "-i", video, "-af", f"silencedetect=n={noise_db}dB:d={min_sil}",
                        "-f", "null", "-"], capture_output=True, text=True)
    starts = [float(x) for x in re.findall(r"silence_start: ([\d.]+)", r.stderr)]
    ends = [float(x) for x in re.findall(r"silence_end: ([\d.]+)", r.stderr)]
    total = duration(video)
    keep, cur = [], 0.0
    for s, e in zip(starts, ends + [total] * (len(starts) - len(ends))):
        if s - cur > 0.15:
            keep.append([cur, s])
        cur = e
    if total - cur > 0.15:
        keep.append([cur, total])
    return [{"s": a, "e": b, "texto": ""} for a, b in keep]

def phrases_from_words(words, gap=0.35):
    """Agrupa palavras em frases quando há uma pausa maior que `gap`."""
    out, cur = [], []
    for w in words:
        if cur and w["s"] - cur[-1]["e"] > gap:
            out.append(cur); cur = []
        cur.append(w)
    if cur:
        out.append(cur)
    return [{"s": p[0]["s"], "e": p[-1]["e"], "texto": " ".join(x["w"] for x in p),
             "tokens": [norm(x["w"]) for x in p if norm(x["w"])]} for p in out]

def merge_close(ph, gap=0.35):
    """Junta frases separadas por pausa curta (respiração no meio da frase)."""
    out = []
    for p in ph:
        if out and p["s"] - out[-1]["e"] < gap:
            o = out[-1]; o["e"] = p["e"]; o["texto"] += " " + p["texto"]; o["tokens"] += p["tokens"]
        else:
            out.append(dict(p))
    return out

def is_retake(a, b):
    """True se a frase `a` parece uma tentativa abandonada que `b` refaz."""
    ta, tb = a["tokens"], b["tokens"]
    if not ta or not tb:
        return False
    n = min(3, len(ta), len(tb))
    same_start = ta[:n] == tb[:n]
    # a é (quase) um começo de b, ou a e b são muito parecidas
    prefix_sim = difflib.SequenceMatcher(None, ta, tb[:len(ta) + 1]).ratio()
    whole_sim = difflib.SequenceMatcher(None, ta, tb).ratio()
    return (same_start and prefix_sim >= 0.6) or whole_sim >= 0.75

# ---------------------------------------------------------------- TENTATIVAS REPETIDAS (regra fixa: fica só a última)
CONECTIVOS = {"entao", "e", "ai", "mas", "porque", "que", "tipo", "olha", "gente"}
NOVA_ORACAO = {"porque", "pois", "que", "mas", "quando", "como", "se", "e", "entao", "tambem", "inclusive"}
COMPARACAO = {"falso", "falsa", "fake", "original"}
PALAVRAS_PROTEGIDAS = {"falso", "falsa", "fake", "original", "muito", "nao", "sim"}   # repetição proposital ("falso, falso")

def _unidades(words, pausa=0.3):
    """Pedaços falados de uma vez: quebra em pausa >= 0,3 s ou no fim de frase (. ? !)."""
    out, cur = [], []
    for i, w in enumerate(words):
        if cur and w["s"] - words[i - 1]["e"] >= pausa:
            out.append(cur); cur = []
        cur.append(i)
        if re.search(r"[.?!…]$", w["w"]):
            out.append(cur); cur = []
    if cur:
        out.append(cur)
    return out

_EXPANDE = {"dele": ["de", "ele"], "dela": ["de", "ela"], "deles": ["de", "eles"], "pro": ["para", "o"],
            "pra": ["para"], "pros": ["para", "os"], "pras": ["para", "as"], "ta": ["esta"], "to": ["estou"],
            "num": ["em", "um"], "numa": ["em", "uma"], "no": ["em", "o"], "na": ["em", "a"]}

def _exp(toks):
    """Tokens com contrações abertas ("dele" = "de ele", "pro" = "para o") para comparar tentativas."""
    out = []
    for t in toks:
        out += _EXPANDE.get(t, [t])
    return out

def _cobertura(ta, tb):
    """Quanto da tentativa ta aparece, na ordem, em tb (0..1)."""
    if not ta or not tb:
        return 0.0
    m = difflib.SequenceMatcher(None, ta, tb, autojunk=False)
    return sum(b.size for b in m.get_matching_blocks()) / len(ta)

def _sim(a, b):
    return difflib.SequenceMatcher(None, a, b).ratio() if a and b else 0.0

# palavras de enchimento / erro: quando aparecem no fim de uma fala, a pessoa abandonou a frase
# (sem "aí"/"nossa"/"uau": "aí" é conectivo e "nossa" é reação de surpresa, que fica)
ENCHIMENTO = {"bla", "blabla", "blablabla", "ahn", "ah", "eh", "hum", "hm", "hmm", "uhm", "aff",
              "putz", "pera", "perai", "errei", "droga", "opa", "ops", "aiai"}
ENCHIMENTO_FORTE = ENCHIMENTO - {"ah", "opa"}   # sozinhas numa fala: só som/erro
# palavras que deixam a frase "pendurada" (a pessoa parou no meio)
PENDURADAS = {"e", "de", "do", "da", "que", "o", "a", "os", "as", "um", "uma", "pra", "para", "com", "no", "na",
              "dele", "dela", "mas", "porque", "se", "seu", "sua", "meu", "minha", "esse", "essa", "nao", "muito", "mais"}
VAZIAS = set("""a o as os um uma uns umas de da do das dos e em no na nos nas pra pro para por pelo pela que com
se eu tu voce voces vc ele ela eles elas isso esse essa esses essas este esta isto aqui ali la ta to e ja so mais
muito muita bem tem ter ser foi era vai vou me te lhe meu minha seu sua seus suas nao sim gente entao mas como
quando onde porque pois tambem ate ou ai tipo assim ne olha bom entao agora tudo nada coisa""".split())


def _radicais(toks):
    """Palavras com sentido, reduzidas ao começo (5 letras): "presente/presentear/presentaço" contam juntas."""
    return {t[:5] for t in _exp(toks) if len(t) >= 2 and t not in VAZIAS and t not in ENCHIMENTO}


def _contraste(ta, tb):
    """A primeira fala tem uma palavra de comparação (falso/original/fake...) que a segunda troca por outra:
    é comparação de propósito ("esse é falso, esse é o original"), não tentativa errada."""
    pa, pb = set(ta) & PALAVRAS_PROTEGIDAS, set(tb) & PALAVRAS_PROTEGIDAS
    return bool(pa) and pa != pb


def _so_enchimento(u, toks):
    return bool(u) and all(toks[i] in ENCHIMENTO_FORTE for i in u)


def _ruido_sem_palavra(words, voz, a, b):
    """Segundos com som de voz entre a e b sem nenhuma palavra transcrita (som de boca, "blá blá" engolido)."""
    if not voz or b - a < 0.15:
        return 0.0
    tot = 0.0
    for s, e in voz:
        s, e = max(s, a + 0.05), min(e, b - 0.05)
        if e <= s:
            continue
        coberto = sum(max(0.0, min(e, w["e"]) - max(s, w["s"])) for w in words if w["e"] > s and w["s"] < e)
        tot += max(0.0, (e - s) - coberto)
    return tot

def limpar_tentativas(words, janela=25.0, voz=None):
    """Marca as palavras de tentativas abandonadas (a pessoa errou e refez). Devolve (manter[bool], removidos).
    1) recomeço: um pedaço falado parecido com o COMEÇO de um pedaço seguinte (até 25 s depois) é tentativa;
       sai ele e tudo entre ele e o recomeço (quando o recomeço vem em até 15 s);
    2) gagueira/recomeço no meio da frase: "pro seu, pro seu marido" -> fica só o segundo "pro seu";
    3) pedaço que é só o começo de uma frase falada logo depois ("Esse sérum..." / "Esse sérum é incrível")."""
    n = len(words)
    toks = [norm(w["w"]) for w in words]
    manter = [True] * n
    removidos = []
    un = [[i for i in u if toks[i]] for u in _unidades(words)]
    un = [u for u in un if u]
    def tirar(i0, i1, motivo):
        if i1 <= i0:
            return
        for k in range(i0, i1):
            manter[k] = False
        removidos.append({"s": words[i0]["s"], "e": words[i1 - 1]["e"], "motivo": motivo,
                          "texto": " ".join(w["w"] for w in words[i0:i1])})
    # 0) frase inventada pelo Whisper no silêncio (cache antigo pode ter): sai sempre
    for a, ua in enumerate(un):
        txt = " ".join(words[i]["w"] for i in ua)
        dur = words[ua[-1]]["e"] - words[ua[0]]["s"]
        ps = [words[i].get("p", 1.0) for i in ua]
        antes = words[ua[0]]["s"] - words[ua[0] - 1]["e"] if ua[0] > 0 else 99
        depois = words[ua[-1] + 1]["s"] - words[ua[-1]]["e"] if ua[-1] + 1 < n else 99
        isolada = antes >= 1.0 and depois >= 1.0
        if len(ua) <= 8 and ALUCINACOES.search(txt):
            tirar(ua[0], ua[-1] + 1, "frase inventada pela transcrição")
        elif 2 <= len(ua) <= 4 and isolada and (dur / len(ua) < 0.13 or sum(ps) / len(ps) < 0.5):
            # ninguém fala 2+ palavras em 0,1 s: é ruído que o Whisper "leu" ("Próximo dia." em 0,06 s)
            tirar(ua[0], ua[-1] + 1, "frase inventada pela transcrição")
    # 1g) FIM DE FALA RECOMEÇADO (relato de 18/12, vídeo IMG 0148: "isso porque... isso porque ele tem"): a pessoa
    #     termina um pedaço com o COMEÇO de uma frase ("A lente é clara, isso porque..."), para, e recomeça a mesma
    #     frase no pedaço seguinte ("isso porque ele tem..."). As regras acima só olham o pedaço inteiro (que aqui não
    #     é tentativa: "A lente é clara" fica) ou repetições sem pausa. Aqui: o FINAL do pedaço é igual ao COMEÇO do
    #     pedaço seguinte -> sai o final repetido e fica a última vez. Compara a fala escrita junta, então "por que" e
    #     "porque", "pra" e "para" contam igual. Frase terminada com . ? ! ("Comprei para mim. Para mim ficou...")
    #     é frase de verdade e não é tocada; palavra de ênfase ("muito, muito", "falso, falso") também não.
    ativos = [u for u in un if manter[u[0]] and not _so_enchimento(u, toks)]
    for pos in range(1, len(ativos)):
        ub = ativos[pos]
        # a tentativa pode ter ficado quebrada em pedaços ("mais marcado, | ainda..." / "mais marcado, | ainda assim"):
        # junta com até 2 pedaços anteriores, sem atravessar um fim de frase
        ua = [i for u in ativos[max(0, pos - 3):pos] for i in u if manter[i]]
        if not ua or not manter[ub[0]]:
            continue
        gap = words[ub[0]]["s"] - words[ua[-1]]["e"]
        ultima = words[ua[-1]]["w"].rstrip()
        fechou = bool(re.search(r"[.?!]$", ultima)) and not ultima.endswith(("...", "…"))
        if gap > 8.0:
            continue
        # o recomeço pode estar quebrado em vários pedaços ("Isso porque..." [pausa] "Isso porque a lente"):
        # compara com a fala seguinte inteira (até 3 pedaços)
        ub_ext = [i for u in ativos[pos:pos + 3] for i in u if manter[i]]
        k = _fim_recomecado(ua, ub_ext, toks, words, gap)
        if not k:
            continue
        if fechou:
            # a transcrição pôs ponto porque ela parou ("...ciclo menstrual, entre várias outras funcionalidades."
            # [2 s] "entre várias outras funcionalidades para você usar"). Só vale se a parte repetida é uma ORAÇÃO
            # que começou depois de vírgula, com 3+ palavras e a 2ª vez continua. "Comprei um para mim. Para mim
            # ficou perfeito" e "Essa é a cor marrom. A cor marrom é..." são frases de verdade e ficam.
            antes_cauda = words[ua[-k] - 1]["w"].rstrip() if ua[-k] > 0 else "."
            # ou: 4+ palavras repetidas IGUAIS, grudadas no fim de outra frase ("mais aberto e olha que legal."
            # [2 s] "E olha que legal, ele combina..."), com pausa e a 2ª vez continuando
            igual = _junto([toks[i] for i in ua[-k:]]) == _junto([toks[i] for i in ub_ext[:k]])
            grudada = ua[-k] > 0 and manter[ua[-k] - 1] and not re.search(r"[.?!]$", antes_cauda)
            if not ((k >= 3 and antes_cauda.endswith((",", ";")) and len(ub_ext) > k)
                    or (k >= 4 and igual and grudada and gap >= 0.5 and len(ub_ext) > k)):
                continue
        if any(re.search(r"[.?!]$", words[i]["w"]) and not words[i]["w"].endswith(("...", "…")) for i in ua[-k:-1]):
            continue      # a parte repetida atravessa um fim de frase: são frases diferentes
        cauda = [toks[i] for i in ua[-k:]]
        if set(cauda) <= PALAVRAS_PROTEGIDAS or _contraste(cauda, [toks[i] for i in ub_ext[:k + 2]]):
            continue
        if k == 1 and not ((cauda[0] in PENDURADAS | CONECTIVOS | NOVA_ORACAO and gap >= 0.3)
                           or (not re.search(r"[.,;:?!…]$", ultima) and gap >= 1.0 and len(cauda[0]) >= 3)):
            continue      # 1 palavra só conta se for de ligação ("e... e não aperta", "que... que deixa") ou se a
                          # pessoa parou nela sem fechar a frase e recomeçou com ela ("Cat Eye, traz" [3 s] "Traz uma")
        tirar(ua[-k], ua[-1] + 1, "recomeço do fim da fala")
    # o que já saiu não conta mais nas regras seguintes (o pedaço "A lente é clara, isso porque..." vira só
    # "A lente é clara," e não é mais confundido com uma tentativa da frase seguinte)
    # 1h) RECOMEÇO ACHADO NA 2ª ESCUTA (bateria de áudio 7): a 2ª escuta só põe palavras que repetem a fala de perto,
    #     então o pedaço logo antes, que começa com a mesma palavra ("Então eu" [pausa] "Então vou tentar", "mais
    #     largo e mais" / "Mais largo e ele"), é a tentativa. Sai o pedaço (até 5 palavras, sem fim de frase).
    i = 0
    while i < n:
        if not (words[i].get("escuta2") and manter[i] and toks[i]) or (i > 0 and words[i - 1].get("escuta2")):
            i += 1
            continue
        run = [x for x in range(i, n) if words[x].get("escuta2") and toks[x]]
        run = run[:next((r for r in range(1, len(run)) if run[r] != run[r - 1] + 1), len(run))]
        antes = []
        for x in range(i - 1, -1, -1):
            if not toks[x] or not manter[x]:
                continue
            if re.search(r"[.?!]$", words[x]["w"]) and not words[x]["w"].endswith(("...", "…")):
                break
            antes.insert(0, x)
            if len(antes) >= 5:
                break
        for c, j in enumerate(antes):
            bloco = antes[c:]
            ant = words[j - 1]["w"].rstrip() if j > 0 else "."
            comeca = j == 0 or re.search(r"[.,;:?!…]$", ant) or words[j]["s"] - words[j - 1]["e"] >= 0.15
            tb = [toks[x] for x in bloco]
            rt = [toks[x] for x in run]
            cobre = sum(any(_parecida(t, u) for u in tb) for t in rt) / len(rt)
            if (_parecida(toks[j], toks[i]) and comeca and cobre >= 0.6 and not set(tb) & COMPARACAO
                    and not set(tb) <= PALAVRAS_PROTEGIDAS):
                tirar(bloco[0], i, "recomeço achado na 2ª escuta")
                break
        i = run[-1] + 1
    # 1j) CHAMADA FINAL REFEITA (19/12, IMG 0007): na parte final do vídeo a pessoa grava a chamada, não gosta e
    #     grava de novo começando igual ("Se estiver aparecendo é porque realmente está disponível. Aproveita." [6 s]
    #     "Se estiver aparecendo não dá bobeira, já aproveita..."). As duas são frases completas, então as regras de
    #     tentativa não tiravam. Aqui: frase completa no último terço da fala, a frase seguinte (até 10 s depois)
    #     começa com as MESMAS 3+ palavras e não é lista ("tem na cor preta. Tem na cor marrom.") -> fica a última.
    frs, cur = [], []
    for i in range(n):
        if not manter[i] or not toks[i]:
            continue
        if cur and words[i]["s"] - words[cur[-1]]["e"] >= 1.0:
            frs.append(cur); cur = []        # pausa longa também fecha a fala ("...é porque ainda" [6 s] "Se...")
        cur.append(i)
        if re.search(r"[.?!…]$", words[i]["w"]):
            frs.append(cur); cur = []
    if cur:
        frs.append(cur)
    if frs:
        t_ini, t_fim = words[frs[0][0]]["s"], words[frs[-1][-1]]["e"]
        corte_final = t_ini + 0.67 * (t_fim - t_ini)
        for a in range(len(frs) - 1):
            fa = frs[a]
            ta = [toks[i] for i in fa]
            if len(ta) < 5 or words[fa[0]]["s"] < corte_final or not manter[fa[0]] or set(ta) & COMPARACAO:
                continue
            for b in range(a + 1, min(len(frs), a + 4)):
                fb = frs[b]
                tb = [toks[i] for i in fb]
                meio = [i for f in frs[a + 1:b] for i in f]
                if words[fb[0]]["s"] - words[fa[-1]]["e"] > 10.0 or len(meio) > 4:
                    break
                if (len(tb) >= 5 and _junto(ta[:3]) == _junto(tb[:3]) and not _so_troca_o_fim(ta, tb, len(tb))
                        and not set(tb) & COMPARACAO):
                    tirar(fa[0], fb[0], "chamada final refeita")   # a tentativa e o resto dela ("Aproveita.")
                    break
    un = [u for u in ([i for i in u if manter[i]] for u in un) if u]
    # 1) recomeços entre pedaços
    for a, ua in enumerate(un):
        if not manter[ua[0]]:
            continue
        ta = [toks[i] for i in ua]
        fim_txt = words[ua[-1]]["w"]
        completa = bool(re.search(r"[.?!]$", fim_txt)) and not fim_txt.endswith(("...", "…")) and len(ta) >= 7
        for b in range(a + 1, min(len(un), a + 10)):
            ub = un[b]
            if words[ub[0]]["s"] - words[ua[0]]["s"] > janela:
                break
            seguinte = [toks[i] for u in un[b:b + 4] for i in u]
            tb = [toks[i] for i in ub]
            if len(ta) == 1:
                eh = False   # palavra solta repetida ("falso, falso") não é erro
            elif completa:
                eh = _sim(ta, tb) >= 0.8 or (_sim(ta, seguinte[:len(ta)]) >= 0.85)
            else:
                mesmo_inicio = ta[0] == seguinte[0] or (len(ta) > 1 and len(seguinte) > 1 and ta[1] == seguinte[1])
                eh = (mesmo_inicio and _sim(ta, seguinte[:len(ta) + 1]) >= 0.6) or _sim(ta, tb) >= 0.75
            if eh and not completa:
                # pedaço FECHADO (termina em . , ! ? com palavra dita com segurança) que não é o começo inteiro do
                # seguinte = lista ou comparação, não tentativa: "Tem na cor preta. Tem na cor marrom."
                fw = words[ua[-1]]
                fechado = (re.search(r"[.?!,;]$", fw["w"]) and not fw["w"].endswith(("...", "…"))
                           and ta[-1] not in PENDURADAS and fw.get("p", 1.0) >= 0.5)
                if fechado and _so_troca_o_fim(ta, seguinte, _tam_frase(words, toks, ub[0])):
                    eh = False
                # frase fechada de comparação ("Esse aqui é falso," [pausa] "e esse aqui é falso também."): cada
                # "falso" é dito de propósito (uma imagem por "falso"), nunca é tentativa
                if fechado and set(ta) & COMPARACAO:
                    eh = False
            if eh and _contraste(ta, seguinte[:len(ta) + 2]):
                eh = False   # "esse aqui é falso ... esse aqui é o original": comparação proposital, não erro
            if eh:
                # fala de verdade entre a tentativa e o refazer (> 2 palavras de outro assunto) = não é tentativa
                meio = [toks[i] for u in un[a + 1:b] if manter[u[0]] for i in u
                        if not (len(u) > 1 and toks[u[0]] == ta[0])]
                if len(meio) > 2 and not _meio_atrapalhado(words, toks, un[a + 1:b], ta, tb, ub):
                    break
                fim = ub[0] if words[ub[0]]["s"] - words[ua[0]]["s"] <= 15 else ua[-1] + 1
                tirar(ua[0], fim, "tentativa repetida")
                break
    # 1c) tentativa errada que foi refeita bem depois (até 75 s): mesma abertura ("Que seja ...") e quase todas as
    #     palavras dela reaparecem, na ordem, numa fala seguinte. Ex. real: "Que seja pancada e difícil dele não"
    #     ... "Que seja um presentaço. E difícil de ele não gostar?" -> fica só a última.
    for a, ua in enumerate(un):
        if not manter[ua[0]]:
            continue
        ta = _exp([toks[i] for i in ua])
        if len(ta) < 5:
            continue
        for b in range(a + 1, len(un)):
            ub = un[b]
            if words[ub[0]]["s"] - words[ua[-1]]["e"] > 75:
                break
            if not manter[ub[0]]:
                continue
            seg = _exp([toks[i] for u in un[b:b + 4] if manter[u[0]] for i in u])
            if seg[:2] != ta[:2]:
                continue
            seg = seg[:len(ta) + 6]
            # entre a tentativa e o refazer não pode ter outra fala de verdade (só silêncio ou outras tentativas)
            meio = [t for u in un[a + 1:b] if manter[u[0]] for t in _exp([toks[i] for i in u])[:99]
                    if _exp([toks[i] for i in u])[:2] != ta[:2]]
            fw = words[ua[-1]]
            fechado = (re.search(r"[.?!,;]$", fw["w"]) and not fw["w"].endswith(("...", "…"))
                       and toks[ua[-1]] not in PENDURADAS and fw.get("p", 1.0) >= 0.5)
            if fechado and (_so_troca_o_fim(ta, seg, _tam_frase(words, toks, ub[0])) or set(ta) & COMPARACAO):
                continue   # frase fechada que só começa igual = lista ("Tem na cor preta. Tem na cor marrom.")
            if len(meio) <= 2 and _cobertura(ta, seg) >= 0.7 and len(seg) >= len(ta) - 1 and not _contraste(ta, seg):
                tirar(ua[0], ua[-1] + 1, "tentativa refeita depois")
                break
    # 1d) MESMA IDEIA, COMEÇO DIFERENTE (relato de 30/11): a pessoa começa, erra, faz um som com a boca
    #     ("blá blá", "ai", "pera") e recomeça a mesma ideia com OUTRAS palavras iniciais. As regras acima só pegam
    #     recomeços que começam igual. Aqui compara o CONTEÚDO (palavras com sentido, sem ordem e sem "de/que/o"):
    #     se a fala seguinte (até 10 s depois) diz quase as mesmas coisas E a primeira foi abandonada (som de boca
    #     sem palavra, palavra de enchimento, final pendurado ou palavras "chutadas" pela transcrição), sai a primeira.
    #     Ganchos/CTAs alternativos completos (frase terminada, sem erro) não são tocados.
    for a, ua in enumerate(un):
        if not manter[ua[0]] or len(ua) < 2:
            continue
        ta = [toks[i] for i in ua if toks[i] not in ENCHIMENTO]
        ra = _radicais(ta)
        if not ra or len(ta) > 30:
            continue
        b = next((k for k in range(a + 1, len(un)) if manter[un[k][0]] and not _so_enchimento(un[k], toks)), None)
        if b is None:
            continue
        ub = un[b]
        gap = words[ub[0]]["s"] - words[ua[-1]]["e"]
        if gap > 10.0:
            continue
        meio = [toks[i] for u in un[a + 1:b] if manter[u[0]] for i in u if toks[i] not in ENCHIMENTO]
        if len(meio) > 2:
            continue
        seguinte = [toks[i] for u in un[b:b + 4] if manter[u[0]] for i in u]
        rb = _radicais(seguinte[:len(ta) + 10])
        comum = len(ra & rb); ov = comum / len(ra)
        ultima = words[ua[-1]]["w"]
        # pendurada = a última palavra deixa a frase no ar ("... e", "... de"). ANTES também valia "sem pontuação",
        # mas os pedaços são quebrados em pausas de 0,3 s: no meio de qualquer frase longa o pedaço fica sem ponto, e
        # quando a fala seguinte repetia o nome do produto ("Saint-Germain", "relógio") o pedaço era apagado como
        # "tentativa". Era isso que cortava palavras no fim das falas (relato de 08/12, ~0:20 do vídeo).
        pendurada = toks[ua[-1]] in PENDURADAS and not ultima.lower().startswith("é")   # "é" verbo != "e"
        ps = [words[i].get("p", 1.0) for i in ua[-2:]]
        enchimento = (any(toks[i] in ENCHIMENTO for i in ua[-3:])
                      or any(toks[i] in ENCHIMENTO for u in un[a + 1:b] for i in u))
        fim_a = words[ua[-1]]["e"]
        ruido = _ruido_sem_palavra(words, voz, fim_a, min(words[ub[0]]["s"], fim_a + 3.0)) >= 0.2
        chutada = sum(ps) / len(ps) < 0.45       # transcrição insegura sozinha é sinal fraco (nome de marca também é)
        sinal = enchimento or ruido or (chutada and ov >= 0.6)
        completa = re.search(r"[.?!]$", ultima) and len(ta) >= 3 and toks[ua[-1]] not in PENDURADAS
        if completa and not enchimento:
            continue          # frase inteira e sem "blá blá": pode ser gancho/CTA alternativo, não é tentativa
        # a fala seguinte precisa RECOMEÇAR a ideia (vir depois de uma parada de verdade), não só continuar a frase
        # a parada é medida até a PRÓXIMA PALAVRA FALADA (mesmo que ela já tenha saído como tentativa): em
        # "que é, inclusive, com... inclusive, com proteção" ela não parou depois do "é" (IMG 4954)
        parada = min(gap, words[ua[-1] + 1]["s"] - words[ua[-1]]["e"]) if ua[-1] + 1 < n else gap
        if parada < 0.45 and not (enchimento or ruido):
            continue
        if (comum >= 2 and ov >= 0.5 and (sinal or pendurada)) or (comum >= 1 and ov >= 0.3 and sinal and len(ta) <= 10):
            fim = ub[0]       # sai a tentativa e o "blá blá" entre ela e o recomeço
            tirar(ua[0], fim, "tentativa refeita com outras palavras")
    # 1e) fala só de enchimento ("blá blá", "ahn", "pera") isolada por pausas: sai
    for ua in un:
        if manter[ua[0]] and _so_enchimento(ua, toks):
            antes = words[ua[0]]["s"] - words[ua[0] - 1]["e"] if ua[0] > 0 else 99
            depois = words[ua[-1] + 1]["s"] - words[ua[-1]]["e"] if ua[-1] + 1 < n else 99
            if antes >= 0.3 and depois >= 0.3:
                tirar(ua[0], ua[-1] + 1, "som de enchimento (blá blá)")
    # 1b) palavra solta, isolada por pausas (a pessoa começou e parou): "Quer ... [pausa] ... Quer presentear"
    for a, ua in enumerate(un):
        if len(ua) != 1 or not manter[ua[0]]:
            continue
        i = ua[0]; t = toks[i]
        antes = words[i]["s"] - words[i - 1]["e"] if i > 0 else 99
        depois = words[i + 1]["s"] - words[i]["e"] if i + 1 < n else 99
        if words[i]["w"].endswith("!") or antes < 0.6 or depois < 0.6 or t in PALAVRAS_PROTEGIDAS or t in CONECTIVOS or t in EXPRESSOES_SURPRESA:
            continue
        prox = words[i + 1] if i + 1 < n else None
        if (prox and depois <= 4.0 and not re.search(r"[.?!,…]$", words[i]["w"])
                and prox["w"][:1].islower() and toks[i + 1] != t):
            # o Whisper deu à palavra o tempo errado, mas ela começa a frase seguinte (o texto continua em
            # minúscula: "Quer" ... "presentear o seu marido?"). Fica, encostada na frase dela.
            words[i]["e"] = round(prox["s"] - 0.03, 3)
            words[i]["s"] = round(prox["s"] - 0.3, 3)
            continue
        # palavra que FECHA a frase ("... de cair o queixo. [pausa] Lindo." / "... é. [pausa] Maravilhoso.") é fala
        # de verdade: só sai se a pessoa recomeçar com ela logo depois, se ela deixa a frase no ar ou se é chute
        recomeca = any(toks[k] == t for k in range(i + 1, min(n, i + 4)) if words[k]["s"] - words[i]["e"] <= 4.0)
        if (re.search(r"[.?!…]$", words[i]["w"]) and not recomeca and t not in PENDURADAS
                and words[i].get("p", 1.0) >= 0.5):
            continue
        tirar(i, i + 1, "palavra solta (começou e parou)")
    # 2) recomeço dentro do pedaço (sem pausa): "você vai, você vai amar"
    i = 0
    while i < n:
        achou = False
        if manter[i]:
            for L in (5, 4, 3, 2):
                for d in range(L, 9):
                    j = i + d
                    if j + L > n or not all(manter[k] for k in range(i, j + L)):
                        continue
                    if words[j]["s"] - words[i]["s"] > 6:
                        break
                    # só dentro da mesma frase: fim de frase (. ? !) ou pausa longa no meio = frases diferentes
                    if any(re.search(r"[.?!…]$", words[k]["w"]) or words[k + 1]["s"] - words[k]["e"] >= 0.6
                           for k in range(i, j)):
                        break
                    # entre a 1ª vez e a repetição, conectivo que abre outra oração ("relógio da Saint-Germain
                    # PORQUE o relógio da Saint-Germain é lindo") = repetição proposital, não recomeço (relato 08/12)
                    if set(toks[i + L:j]) & NOVA_ORACAO:
                        continue
                    # repetição de 2 palavras só é gagueira se for COLADA ("pro seu, pro seu marido") ou se o que
                    # ficou no meio for 1 palavra insegura/cortada. Relato de 11/12: "que você vai cair para trás na
                    # hora QUE VOCÊ olhar" e "com qualquer personalidade, COM QUALQUER look" são frases normais; a
                    # regra apagava o meio e deixava "que você olhar aqui no carrinho laranja" solto no vídeo.
                    if d > L:
                        # a 1ª vez só é tentativa se for o COMEÇO INTEIRO da 2ª ("isso porque ele, isso porque ele tem")
                        # ou se o que sobrou no meio for 1 palavra insegura/cortada. Se a 1ª vez termina com outra
                        # palavra dita com segurança, é fala de verdade: "tem na cor PRETA, tem na cor MARROM" (lista,
                        # a regra antiga apagava "Tem na cor preta"), "que você vai cair para trás na hora que você
                        # olhar" e "com qualquer personalidade, com qualquer look" (relato de 11/12).
                        meio_ws = words[i + L:j]
                        prefixo = toks[j + L:j + L + (d - L)] == toks[i + L:j]
                        # trocou 1 palavra e repetiu o resto ("um dos FORMATOS mais vendidos, esse aqui é um dos
                        # MODELINHOS mais vendidos da marca", IMG 0148): metade ou mais do resto reaparece na 2ª vez
                        # (e a ÚLTIMA palavra da 1ª vez também reaparece; senão é lista: "tem na cor preta, tem na cor marrom")
                        meio_t, resto2 = toks[i + L:j], toks[j + L:j + d]
                        iguais = sum(1 for a, b in zip(meio_t, resto2) if a == b)
                        prefixo = prefixo or (d - L >= 2 and len(resto2) == d - L and iguais * 2 >= d - L
                                              and meio_t[-1] == resto2[-1])
                        duvida = len(meio_ws) == 1 and (meio_ws[0].get("p", 1.0) < 0.5
                                                        or meio_ws[0]["w"].endswith(("-", "…", "...")))
                        if not (prefixo or duvida):
                            continue
                    if set(toks[i:j]) & COMPARACAO:
                        continue   # "esse é falso, esse é falso e esse é o original": repetição de propósito
                    if L >= 3 and d - L > 3:
                        continue   # muita fala entre as duas vezes: é frase nova que repete o começo, não gagueira
                    if (toks[i:i + L] == toks[j:j + L] or _junto(toks[i:i + L]) in {_junto(toks[j:j + L2]) for L2 in (L - 1, L + 1) if L2 >= 2}) and not (set(toks[i:i + L]) <= PALAVRAS_PROTEGIDAS) \
                            and not _contraste(toks[i:j], toks[j:j + (j - i) + 2]):
                        tirar(i, j, "recomeço no meio da frase"); achou = True; break
                if achou:
                    break
        i = i + 1
    # 2b) palavrinha dobrada sem pausa ("esse óculos aqui, aqui, inclusive", IMG 4954): sai a 1ª. Só palavras de
    #     apoio; "muito, muito", "falso, falso", "corre, corre" e "não, não" são de propósito e ficam.
    for i in range(n - 1):
        cru = lambda k: re.sub(r"[^\w]", "", words[k]["w"].lower())    # com acento: "e" (conjunção) != "é" (verbo)
        if (manter[i] and manter[i + 1] and toks[i] and cru(i) == cru(i + 1) and toks[i] in DOBRA_TIRA
                and words[i + 1]["s"] - words[i]["e"] < 0.6 and not re.search(r"[.?!]$", words[i]["w"])):
            tirar(i, i + 1, "palavra dobrada")
    # 1f) conectivo solto no FIM de uma fala, antes de uma parada longa ("...com qualquer look, então..." [9 s]):
    #     a pessoa ia continuar e parou. Sozinho ele emendava na parte seguinte do vídeo ("então a Saint Germain não
    #     trabalha...", achado em 11/12 no vídeo exportado). Sai só a palavra; o resto da fala fica.
    for i in range(1, n):
        if not manter[i] or not manter[i - 1] or toks[i] not in SOLTO_FIM:
            continue
        depois = words[i + 1]["s"] - words[i]["e"] if i + 1 < n else 99
        antes = words[i]["s"] - words[i - 1]["e"]
        reticencias = words[i]["w"].rstrip().endswith(("...", "…"))
        if depois >= 1.5 and (reticencias or re.search(r"[,;]$", words[i - 1]["w"])) and antes < 1.0:
            tirar(i, i + 1, "conectivo solto no fim da fala")
    removidos.sort(key=lambda r: r["s"])
    return manter, removidos

DOBRA_TIRA = {"aqui", "ali", "la", "o", "a", "os", "as", "um", "uma", "de", "da", "do", "que", "e", "eu", "ele",
              "ela", "pra", "para", "com", "no", "na", "esse", "essa", "isso", "se", "me", "ta", "tipo", "ai"}
SOLTO_FIM = {"entao", "e", "ai", "mas", "tipo", "porque", "que"}

_ESCRITA = {"pra": "para", "pro": "parao", "pros": "paraos", "pras": "paraas", "ta": "esta", "to": "estou",
            "tava": "estava", "ce": "voce", "vc": "voce", "num": "emum", "numa": "emuma"}


def _junto(toks):
    """Fala escrita junta, sem espaço e com as formas faladas abertas: "por que" = "porque", "pra" = "para"."""
    return "".join(_ESCRITA.get(t, t) for t in toks)


def _meio_atrapalhado(words, toks, unidades, ta, tb, ub):
    """Entre a 1ª tentativa e o refazer a pessoa continuou um pouco, se enrolou e PAROU para recomeçar do zero.
    Caso real (IMG 4954): "é aquele óculos elegante. Pra uma mulher mais tradicional, não é tradicional." [3 s]
    "é aquele óculos elegante para uma mulher mais clássica." Vale só quando:
      - o refazer começa repetindo a 1ª fala INTEIRA (ela recomeçou do mesmo ponto);
      - o meio é curto (até 12 palavras), sem pergunta no fim ("..., não é?" é fala normal);
      - o meio mostra que ela se enrolou: palavra que a transcrição não entendeu, "blá blá"/"ahn", reticências
        ou autocorreção ("não é", "não, é");
      - ela parou (>= 1 s) antes de recomeçar."""
    idx = [i for u in unidades for i in u]
    if not idx or len(idx) > 12 or len(ta) < 2 or tb[:len(ta)] != ta:
        return False
    ultima = words[idx[-1]]["w"].rstrip()
    if ultima.endswith("?") or words[ub[0]]["s"] - words[idx[-1]]["e"] < 1.0:
        return False
    tm = [toks[i] for i in idx]
    enrolou = (any(words[i].get("p", 1.0) < 0.5 for i in idx) or any(t in ENCHIMENTO for t in tm)
               or ultima.endswith(("...", "…", "-"))
               or any(tm[k] == "nao" and tm[k + 1] == "e" for k in range(len(tm) - 1)))
    return enrolou


def _tam_frase(words, toks, i0):
    """Quantas palavras tem a frase que começa em i0 (até o . ? ! que a fecha)."""
    n = 0
    for k in range(i0, min(len(words), i0 + 40)):
        n += bool(toks[k])
        if re.search(r"[.?!]$", words[k]["w"]) and not words[k]["w"].endswith(("...", "…")):
            break
    return n


def _so_troca_o_fim(ta, tb, nb=None):
    """Lista falada: as duas falas são iguais menos a ÚLTIMA palavra ("Tem na cor preta." / "Tem na cor marrom.",
    "Serve para rosto quadrado." / "Serve para rosto redondo."). Quando a 1ª fala é fechada (termina em . , ! ?)
    isso é fala de verdade e não tentativa. Erro trocando mais coisa ("Que seja pancada e difícil," / "que seja um
    presentaço") continua sendo tentativa."""
    n = len(ta)
    if nb is not None and nb > n + 2:
        return False   # a 2ª frase vai bem além (refez e completou): "Vem com essa aqui." / "Vem com essa case para
                       # você proteger o seu óculos." (IMG 4954) é tentativa, não lista
    return n >= 2 and len(tb) >= n and ta[:-1] == tb[:n - 1] and _junto(ta[-1:]) != _junto(tb[n - 1:n])


def _som(t):
    """Como a palavra soa, para comparar grafias que o Whisper troca em nome de marca ("Ryu" / "Rio")."""
    t = t.replace("ph", "f").replace("y", "i").replace("w", "u").replace("k", "c").replace("ss", "s")
    return re.sub(r"o$", "u", re.sub(r"e$", "i", t))

def _fim_recomecado(ua, ub, toks, words, gap=0.0):
    """Quantas palavras do FIM do pedaço ua a pessoa repetiu no COMEÇO do pedaço ub (0 = nenhuma). Pega também a
    última palavra cortada no meio ("isso porque e-" / "isso porque ele")."""
    tb = [toks[i] for i in ub]
    for k in range(min(len(ua), 8), 0, -1):
        cauda = [toks[i] for i in ua[-k:]]
        alvo = _junto(cauda)
        for m in range(max(1, k - 2), min(len(tb), k + 2) + 1):
            if _junto(tb[:m]) == alvo:
                return k
        ultima = words[ua[-1]]
        hifen = ultima["w"].rstrip().endswith("-")
        # parou numa palavra de ligação e recomeçou trocando ela: "isso porque o..." / "Isso porque a lente" (IMG 0148)
        if k >= 3 and (toks[ua[-1]] in PENDURADAS or ultima["w"].rstrip().endswith(("...", "…", "-"))):
            ini = _junto(cauda[:-1])
            if any(_junto(tb[:m]) == ini and len(tb) > m for m in range(max(1, k - 3), min(len(tb), k + 1) + 1)):
                return k
        # última palavra que a transcrição escreveu de outro jeito na tentativa ("mas a Ryu" / "Mas a Rio acabou"):
        # parecida (mesma 1ª letra, ≥ 60% igual), sem pontuação depois dela, e o recomeço continua
        if k >= 3 and len(cauda[-1]) >= 3 and not re.search(r"[,.;:!?]$", ultima["w"].rstrip()):
            ini = _junto(cauda[:-1])
            for m in range(max(1, k - 2), min(len(tb), k + 1) + 1):
                if len(tb) > m and _junto(tb[:m - 1]) == ini and tb[m - 1] != cauda[-1] and len(tb[m - 1]) >= 3 \
                        and tb[m - 1][0] == cauda[-1][0] \
                        and difflib.SequenceMatcher(None, _som(tb[m - 1]), _som(cauda[-1])).ratio() >= 0.6:
                    return k
        # 4+ palavras iguais e a última trocada, parando SEM pontuação e com pausa longa antes de recomeçar
        # ("se estiver aparecendo é porque ainda" [6 s] "Se estiver aparecendo é porque realmente está..."): a
        # pessoa desistiu da frase. Lista fecha com vírgula/ponto ("ele serve para rosto quadrado, ...") e fica.
        if k >= 5 and gap >= 1.0 and not re.search(r"[,.;:!?…-]$", ultima["w"].rstrip()):
            ini = _junto(cauda[:-1])
            if any(_junto(tb[:m]) == ini and len(tb) > m for m in range(max(1, k - 2), min(len(tb), k) + 1)):
                return k
        if k >= 2 and (len(cauda[-1]) >= 2 or hifen):
            cortada = hifen or ultima["w"].rstrip().endswith(("...", "…")) or ultima.get("p", 1.0) < 0.5
            inicio = _junto(cauda[:-1])
            for m in range(max(1, k - 2), min(len(tb), k + 2) + 1):
                if cortada and _junto(tb[:m - 1]) == inicio and tb[m - 1].startswith(cauda[-1]) and tb[m - 1] != cauda[-1]:
                    return k
    return 0

def limpar(tr):
    """Transcrição -> (palavras mantidas, removidos, frases limpas). Usado no plano E na prévia de ganchos/CTAs,
    para os dois enxergarem a MESMA fala (sem as tentativas erradas)."""
    words = tr.get("palavras") or []
    if tr.get("versao", 1) < 2 or not words:
        return words, [], tr.get("frases") or []
    manter, removidos = limpar_tentativas(words, voz=tr.get("trechos_voz"))
    kept = [w for w, m in zip(words, manter) if m]
    return kept, removidos, frases_das_palavras(kept)

def detect_capa(video, max_t=0.6, limiar=0.30):
    """Se o bruto abre com um take curto (corte de cena nos primeiros ~0.6 s), devolve esse take como capa."""
    r = subprocess.run(["ffmpeg", "-v", "info", "-t", str(max_t), "-i", video, "-vf",
                        f"select='gt(scene,{limiar})',showinfo", "-an", "-f", "null", "-"],
                       capture_output=True, text=True).stderr
    ts = [float(m) for m in re.findall(r"pts_time:([0-9.]+)", r)]
    ts = [t for t in ts if 0.02 < t <= max_t]
    if ts:
        return {"s": 0.0, "e": round(ts[0], 3), "origem": "bruto (já definida pelo criador)"}
    return None

# ---------------------------------------------------------------- REAÇÃO DE SURPRESA (Eduardo, 2026-11-16)
# Não depende da palavra "uau": é uma CATEGORIA (espanto, impressionado, surpresa). Três sinais somam nota:
#   1) fala: qualquer expressão de espanto do português falado (lista abaixo, sem acento);
#   2) voz: o trecho é bem mais alto que a média da pessoa (pico de energia), típico de reação;
#   3) forma: frase curta e exclamativa ("!" na transcrição, poucas palavras).
# O Claude ainda confere o rosto nos frames (olhos/boca abertos, mão na boca) antes de usar.
EXPRESSOES_SURPRESA = (
    "uau", "wow", "nossa", "nossasenhora", "caraca", "caramba", "carai", "meudeus", "mds", "jesus", "socorro",
    "gente", "queisso", "olhaisso", "olhasoisso", "olhaque", "naoacredito", "naotoacreditando", "serio", "eita", "vixe",
    "mano", "minhanossa", "queabsurdo", "absurdo", "surreal", "impressionante", "incrivel", "chocada", "chocado",
    "quelindo", "quelinda", "perfeito", "perfeita", "apaixonada", "apaixonado", "oxe", "uhul", "aaah", "ahh", "ohh", "oh",
)

def detectar_surpresas(video, frases, nota_min=1.5):
    if not frases:
        return []
    niveis = []
    for f in frases:
        try:
            env = _env_db(video, f["s"], f["e"])
            niveis.append(max(env) if env else -60.0)
        except Exception:
            niveis.append(-60.0)
    ordenado = sorted(niveis); mediana = ordenado[len(ordenado) // 2]
    out = []
    for f, pico in zip(frases, niveis):
        t = norm(f["texto"].replace(" ", ""))
        palavras = [norm(w) for w in f["texto"].split() if norm(w)]
        nota, motivos = 0.0, []
        # dentro do texto colado só expressões longas: "eita" casava com "aprovEITA" (relato de 08/12)
        expr = next((x for x in EXPRESSOES_SURPRESA if t.startswith(x) or (len(x) >= 7 and x in t[:24])
                     or any(w == x for w in palavras[:4])), None)
        if expr:
            nota += 1.5; motivos.append(f"fala de espanto ({expr})")
        if pico - mediana >= 6:
            nota += 1.0; motivos.append(f"voz {pico - mediana:.0f} dB acima do normal")
        if "!" in f["texto"] or (len(palavras) <= 3 and f["e"] - f["s"] <= 1.6):
            nota += 0.5; motivos.append("frase curta/exclamativa")
        if nota >= nota_min:
            out.append({"s": f["s"], "e": f["e"], "texto": f["texto"], "nota": round(nota, 1), "motivos": motivos})
    return sorted(out, key=lambda m: -m["nota"])

def plan(video, use_transcript=True, pad_in=0.06, pad_out=0.12):
    tr_path, plan_path, _ = paths(video)
    total = duration(video)
    removed = []
    tr = json.load(open(tr_path)) if use_transcript and os.path.exists(tr_path) else {}
    if tr.get("versao", 1) >= 2 and tr.get("palavras"):
        # palavra a palavra: tira as tentativas erradas (fica a última) e corta as pausas entre as falas
        kept_w, removed, _ = limpar(tr)
        todas = tr["palavras"]
        pos = {id(w): k for k, w in enumerate(todas)}
        keep, cur = [], None
        apagadas = [(r["s"], r["e"]) for r in removed]
        for w in kept_w:
            buraco = cur and any(cur["e"] - 0.01 <= a and b <= w["s"] + 0.01 for a, b in apagadas)
            if cur and not buraco and w["s"] - cur["e"] < 0.35:
                cur["e"] = w["e"]; cur["texto"] += " " + w["w"]
            else:
                cur = {"s": w["s"], "e": w["e"], "texto": w["w"], "_i0": pos[id(w)]}
                keep.append(cur)
            cur["_i1"] = pos[id(w)]
        # vizinho apagado (tentativa errada): a folga do corte não pode entrar nele
        for p in keep:
            i0, i1 = p.pop("_i0"), p.pop("_i1")
            antes = todas[i0 - 1] if i0 > 0 else None
            depois = todas[i1 + 1] if i1 + 1 < len(todas) else None
            if depois is not None and any(r["s"] <= depois["s"] <= r["e"] for r in removed):
                p["limite_fim"] = round(depois["s"] + 0.04, 3)
            if antes is not None and any(r["s"] <= antes["e"] <= r["e"] for r in removed):
                p["limite_ini"] = round(antes["e"] - 0.04, 3)
    elif use_transcript and tr:
        if tr.get("frases"):
            ph = [dict(f, tokens=[norm(x) for x in f["texto"].split() if norm(x)]) for f in tr["frases"]]
            ph = merge_close(ph)
        else:
            ph = phrases_from_words(tr["palavras"])
        keep = []
        for i, p in enumerate(ph):
            nxt = ph[i + 1: i + 3]  # compara com as 2 frases seguintes
            if any(is_retake(p, q) for q in nxt):
                removed.append({"s": p["s"], "e": p["e"], "texto": p["texto"], "motivo": "tentativa repetida"})
                continue
            keep.append(p)
    else:
        keep = silence_segments(video)
    segs = []
    for k, p in enumerate(keep):
        s, e = max(0, p["s"] - pad_in), min(total, p["e"] + pad_out)
        if p.get("limite_fim") is not None:
            e = max(p["e"], min(e, p["limite_fim"]))
        if p.get("limite_ini") is not None:
            s = min(p["s"], max(s, p["limite_ini"]))
        if segs and s - segs[-1]["e"] < 0.08 and "limite_fim" not in segs[-1]:      # emenda trechos colados
            segs[-1]["e"] = max(segs[-1]["e"], e); segs[-1]["texto"] += " " + p["texto"]
            for kk in ("limite_fim",):
                if kk in p: segs[-1][kk] = p[kk]
        else:
            segs.append({"s": round(s, 3), "e": round(e, 3), "texto": p["texto"],
                         **{kk: p[kk] for kk in ("limite_fim", "limite_ini") if kk in p}})
    # zoom em cortes: alterna 1.0 / 1.15 a cada ~8-15s de vídeo final, nunca em trecho < 1.2s
    t_out, last_zoom_at, zoomed = 0.0, -99, False
    for sg in segs:
        dur = sg["e"] - sg["s"]
        if t_out - last_zoom_at >= 8 and dur >= 1.2:
            zoomed = not zoomed; last_zoom_at = t_out
        sg["zoom"] = 1.0   # padrão clean: sem punch-in (Eduardo pediu edição simples)
        t_out += dur
    # REAÇÃO DE SURPRESA (antes "uau"): categoria, não palavra. Ver detectar_surpresas().
    momentos_surpresa = []
    if tr:
        momentos_surpresa = detectar_surpresas(video, tr.get("frases", []))
    data = {
        "fonte": os.path.basename(video),
        # UAU NA FRENTE é OPCIONAL (decisão do Eduardo): só liga se a pessoa pedir para ESTE vídeo.
        # REGRA FIXA (Eduardo): todo vídeo começa com 0.1 s de CAPA (frame p/ thumbnail do TikTok).
        # Se o bruto já abre com um take curto de capa, ele é detectado e mantido; senão o Claude
        # escolhe o melhor take (confere nos frames) e preenche {"s": t, "e": t+0.1}.
        "capa": detect_capa(video),
        "surpresa_no_inicio": False,   # True = abre o vídeo com a reação de surpresa escolhida (opcional, por vídeo)
        "surpresa_escolhida": None,    # {"s":..,"e":..} (1-2 s, do bruto) — Claude confere nos frames (rosto/expressão)
        "momentos_surpresa": momentos_surpresa,  # candidatos com nota e motivos; se houver e não foi pedido -> SUGERIR
        "duracao_original": round(total, 2),
        "velocidade": VELOCIDADE,
        "duracao_final": round(t_out / VELOCIDADE, 2),
        "trechos": segs,
        "removidos": removed,
        # preenchido pelo Claude depois de ler a transcrição.
        # Tempos de "titulo" e "sobreposicoes" são no VÍDEO FINAL (depois dos cortes).
        # headline OPCIONAL (Eduardo): "ativo": False = vídeo sem texto na tela. "x"/"y" = centro do texto
        # em fração da tela (0..1), escolhidos pela pessoa; sem x/y usa o centro e y=0.60.
        "titulo": {"texto": "", "ate": 6.0, "ativo": True},
        "legenda_corrida": False,
        "sobreposicoes": [
            # {"tipo": "imagem", "arquivos": ["a.jpg"], "de": 1.0, "ate": 3.0},
            # {"tipo": "lado_a_lado", "arquivos": ["antes.jpg", "depois.jpg"], "de": 10, "ate": 13},
            # {"tipo": "avaliacoes", "arquivos": ["r1.png", "r2.png", "r3.png"], "de": 40, "intervalo": 0.7, "ate": 45}
        ],
    }
    json.dump(data, open(plan_path, "w"), ensure_ascii=False, indent=1)
    if momentos_surpresa:
        print(f"SUGESTÃO: {len(momentos_surpresa)} possível(is) reação(ões) de surpresa -> "
              + "; ".join(f"{m['s']:.1f}s '{m['texto'][:40]}' ({', '.join(m['motivos'])})" for m in momentos_surpresa[:5])
              + ". Não aplicado (opcional). Para versão alternativa: conferir nos frames, preencher surpresa_escolhida e rodar render --surpresa.")
    print(f"{len(segs)} trechos, {len(removed)} tentativas removidas, "
          f"{total:.1f}s -> {t_out / VELOCIDADE:.1f}s (em {VELOCIDADE}x)  -> {plan_path}")

# ---------------------------------------------------------------- 3) render
def esc_text(t):
    # a fonte não tem emoji (sairia um quadrado): remove emojis/símbolos fora do BMP
    t = "".join(c for c in t if ord(c) < 0x2600 or 0x3000 <= ord(c) < 0xD800).strip()
    t = re.sub(r"[ \t]+", " ", t)
    return t.replace("\\", "\\\\").replace(":", "\\:").replace("'", "’").replace("%", "\\%")

def wrap(text, max_chars=22):
    lines, cur = [], ""
    for w in text.split():
        if len(cur) + len(w) + 1 > max_chars and cur:
            lines.append(cur); cur = w
        else:
            cur = (cur + " " + w).strip()
    if cur:
        lines.append(cur)
    return "\n".join(lines)

def tap_sound(path):
    if not os.path.exists(path):
        run(["ffmpeg", "-y", "-f", "lavfi", "-i", "sine=f=1800:d=0.09", "-f", "lavfi", "-i",
             "sine=f=2600:d=0.09", "-filter_complex",
             "[0][1]amix=2,afade=t=out:st=0.01:d=0.08,volume=2.5", path])
    return path

def word_captions(video, data):
    """Mapeia palavras da transcrição para o tempo do vídeo final."""
    cache = {}
    def words_of(src):
        if src not in cache:
            tr = paths(src)[0]
            cache[src] = json.load(open(tr))["palavras"] if os.path.exists(tr) else []
        return cache[src]
    out, t0 = [], 0.0
    for sg in data["trechos"]:
        for w in words_of(sg.get("fonte", video)):
            if sg["s"] <= w["s"] and w["e"] <= sg["e"] + 0.05:
                v = float(data.get("velocidade", VELOCIDADE))
                out.append(((t0 + w["s"] - sg["s"]) / v, (t0 + w["e"] - sg["s"]) / v, w["w"]))
        t0 += sg["e"] - sg["s"]
    return out

# ---------------------------------------------------------------- MONTAGEM DOS TRECHOS (sem travadas, sem imagem quebrada)
FPS = 30
SR = 48000
progresso_trechos = None   # o worker liga aqui uma função (0..1) para a barra da Fila andar durante a montagem
ERROS_DECODIFICACAO = re.compile(r"error while decoding|corrupt|invalid nal|missing reference|"
                                 r"decode_slice|concealing|could not find ref|no frame!|too many packets buffered", re.I)


def _info_video(path):
    """Rotação e cor do bruto (uma consulta por arquivo)."""
    if path not in _INFO_CACHE:
        _INFO_CACHE[path] = {"hdr": is_hdr(path)}
    return _INFO_CACHE[path]
_INFO_CACHE = {}


def _cmd_trecho(src, s, e, vel, saida, reduzir_ruido=True, recuo=0.0, hdr=False):
    """Um trecho do bruto -> arquivo com imagem e áudio do MESMO tamanho exato.
    - imagem: quadros regulares a 30 fps desde o instante 0 do trecho (fps start_time=0); se o bruto acabar antes
      (quadros faltando/irregulares do iPhone), repete o último quadro só até o fim do trecho, nunca além;
    - áudio: começa no 0 (silêncio se o bruto começar atrasado) e tem exatamente o mesmo tamanho da imagem;
    - recuo: em vez de buscar direto no ponto do corte, decodifica desde alguns segundos antes (modo seguro, usado
      quando a busca rápida deu erro de decodificação = imagem desconfigurada/quadros cinza ou verdes).
    Gravado sem perda (x264 lossless + PCM): a qualidade final depende só da exportação final."""
    d = e - s
    n = max(1, round(d / vel * FPS))           # quadros do trecho no vídeo final
    amostras = round(n / FPS * SR)              # áudio com o mesmo tamanho exato
    tm = TONEMAP_HDR if hdr else "format=yuv420p,"
    ini = max(0.0, s - recuo)
    off = s - ini                                # quanto pular dentro do que foi decodificado
    nr = "highpass=f=80,afftdn=nf=-25:tn=1," if reduzir_ruido else ""
    fc = (f"[0:v]trim=start={off:.3f}:end={off + d:.3f},setpts=(PTS-{off:.3f}/TB)/{vel},{tm}"
          f"scale={W}:{H}:force_original_aspect_ratio=increase:flags=lanczos,crop={W}:{H},setsar=1,"
          f"fps={FPS}:start_time=0,tpad=stop_mode=clone:stop_duration={n / FPS + 1:.3f},"
          f"trim=end_frame={n},setpts=N/{FPS}/TB[v];"
          f"[0:a]aresample={SR}:first_pts=0,atrim=start={off:.3f}:end={off + d:.3f},asetpts=PTS-STARTPTS,"
          f"aformat=sample_fmts=fltp:channel_layouts=stereo,{nr}"
          # fade de 20/30 ms nas pontas (sem estalo). Antes era feito com "areverse", que segura o áudio do trecho
          # inteiro na memória: em trecho longo o ffmpeg descartava quadros de imagem esperando o áudio = TRAVADA
          f"afade=t=in:d=0.02,afade=t=out:st={max(0.0, d - 0.03):.3f}:d=0.03,"
          f"{'atempo=' + str(vel) + ',' if abs(vel - 1) > 1e-3 else ''}"
          f"apad,atrim=end_sample={amostras},asetpts=N/{SR}/TB[a]")
    return (["ffmpeg", "-y", "-v", "warning", "-ss", f"{ini:.3f}", "-i", src, "-filter_complex", fc,
             "-map", "[v]", "-map", "[a]", "-max_muxing_queue_size", "100000",
             "-c:v", "libx264", "-preset", "ultrafast", "-qp", "0", "-threads", "2",
             "-pix_fmt", "yuv420p", "-c:a", "pcm_s16le", "-ar", str(SR), "-ac", "2", saida], n, amostras)


def _gerar_trecho(args):
    i, sg, video, vel, pasta, reduzir_ruido = args
    src = sg.get("fonte", video)
    hdr = _info_video(src)["hdr"]
    saida = os.path.join(pasta, f"t{i:04d}.mkv")
    tentativas = [0.0, 3.0]                      # 1) busca rápida  2) modo seguro: decodifica desde 3 s antes
    aviso = ""
    for recuo in tentativas:
        cmd, n, amostras = _cmd_trecho(src, sg["s"], sg["e"], vel, saida, reduzir_ruido, recuo, hdr)
        r = subprocess.run(cmd, capture_output=True, text=True)
        problema = r.returncode != 0 or ERROS_DECODIFICACAO.search(r.stderr or "")
        if not problema:
            return saida, n, amostras, aviso
        aviso = f"trecho {i} ({sg['s']:.2f}-{sg['e']:.2f}s): {(r.stderr or '').strip()[-300:]}"
    if r.returncode != 0:
        sys.stderr.write(r.stderr[-4000:])
        raise SystemExit(f"falhou: trecho {i} ({sg['s']:.2f}-{sg['e']:.2f}s)")
    return saida, n, amostras, aviso + " (mantido no modo seguro)"


def montar_trechos(video, trechos, vel, pasta, reduzir_ruido=True, paralelo=None):
    """Gera cada trecho separado (em paralelo) e emenda todos sem recodificar. Devolve o arquivo da base
    (já cortada e acelerada). Confere no fim: imagem e áudio têm de ter o mesmo tamanho (sem travada)."""
    from concurrent.futures import ThreadPoolExecutor
    pasta = os.path.abspath(pasta)
    os.makedirs(pasta, exist_ok=True)
    paralelo = paralelo or max(1, min(6, (os.cpu_count() or 2) // 2))
    jobs = [(i, sg, video, vel, pasta, reduzir_ruido) for i, sg in enumerate(trechos)]
    res, feitos = [None] * len(jobs), 0
    with ThreadPoolExecutor(paralelo) as ex:
        futuros = {ex.submit(_gerar_trecho, j): j[0] for j in jobs}
        from concurrent.futures import as_completed
        for fu in as_completed(futuros):
            res[futuros[fu]] = fu.result(); feitos += 1
            if progresso_trechos:
                try:
                    progresso_trechos(feitos / len(jobs))
                except Exception:
                    pass
    for _, _, _, aviso in res:
        if aviso:
            print("AVISO decodificação:", aviso)
    lista = os.path.join(pasta, "lista.txt")
    with open(lista, "w") as f:
        for saida, _, _, _ in res:
            f.write("file '" + saida.replace("'", "'\\''") + "'\n")
    base = os.path.join(pasta, "base.mkv")
    run(["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", lista, "-c", "copy", base])
    # conferência: quadros e amostras esperados x gerados
    quadros = sum(n for _, n, _, _ in res); amostras = sum(a for _, _, a, _ in res)
    r = subprocess.run(["ffprobe", "-v", "error", "-count_packets", "-show_entries",
                        "stream=codec_type,nb_read_packets", "-of", "json", base], capture_output=True, text=True)
    try:
        st = {s["codec_type"]: int(s.get("nb_read_packets", 0)) for s in json.loads(r.stdout)["streams"]}
        if st.get("video") != quadros:
            print(f"AVISO: base com {st.get('video')} quadros, esperado {quadros}")
    except Exception as e:
        print("conferência da base não rodou:", e)
    print(f"{len(trechos)} trechos montados: {quadros / FPS:.2f}s de imagem, {amostras / SR:.2f}s de áudio")
    return base


def render(video, out=None, images_root=None, sound=None, surpresa=False, uau=False):
    _, plan_path, default_out = paths(video)
    out = out or default_out
    data = json.load(open(plan_path))
    surpresa = surpresa or uau
    if surpresa or data.get("surpresa_no_inicio") or data.get("uau_no_inicio"):
        u = (data.get("surpresa_escolhida") or data.get("uau_escolhido")
             or (data.get("momentos_surpresa") or data.get("momentos_uau") or [None])[0])
        if not u:
            raise SystemExit("reação de surpresa pedida, mas o plano não tem 'surpresa_escolhida' nem 'momentos_surpresa'")
        clip = {"s": u["s"], "e": min(u["e"], u["s"] + 2.5), "zoom": 1.0, "texto": "reação de surpresa (prévia)"}
        data["trechos"] = [clip] + data["trechos"]
        shift = (clip["e"] - clip["s"]) / float(data.get("velocidade", VELOCIDADE))
        for ov in data.get("sobreposicoes", []):   # empurra os tempos das imagens/título
            for k in ("de", "ate"):
                if k in ov: ov[k] += shift
            for p in ov.get("pontos", []):
                p["de"] += shift
                if "ate" in p: p["ate"] += shift
            if "tempos" in ov: ov["tempos"] = [t + shift for t in ov["tempos"]]
        if data.get("titulo"): data["titulo"]["ate"] = data["titulo"].get("ate", 6) + shift
        if surpresa and out == default_out:
            out = default_out.replace("_editado.mp4", "_editado_versao_surpresa.mp4")
    font = next(f for f in FONT_CANDIDATES if os.path.exists(f))
    # TRAVADAS (relato de 30/11): antes todos os trechos entravam juntos num filtro "concat". Quando a imagem de um
    # trecho saía um pouco mais curta que o áudio (vídeo de iPhone com quadros irregulares, fim de arquivo, quadro
    # perdido na busca), o concat deixava um BURACO na imagem: ela congelava enquanto o áudio seguia, e o atraso se
    # somava a cada corte. Agora cada trecho é gerado sozinho, com imagem e áudio do MESMO tamanho exato (em quadros),
    # e só depois os trechos são emendados sem recodificar. Ver montar_trechos().
    if data.get("proteger_silabas", True):
        data["trechos"] = proteger_silabas(data["trechos"], video)
    vel = float(data.get("velocidade", VELOCIDADE))
    base = montar_trechos(video, data["trechos"], vel, os.path.splitext(out)[0] + "_trechos",
                          reduzir_ruido=data.get("reduzir_ruido", True))
    inputs = ["-i", base]
    fc = ["[0:v]null[vs]", "[0:a]anull[as]"]   # base já cortada e acelerada; tempos de título/imagens são nela
    last, alast0 = "vs", "as"
    taps = []  # momentos de "toque"
    idx = 1
    def snd_path(name):
        p = os.path.join(HERE, "sons", f"{name}.wav")
        return p if os.path.exists(p) else None   # sem arquivo aprovado = sem som
    def add_image(path, width, x_expr, y_expr, t_in, t_out, angle=0):
        nonlocal idx, last
        full = path if os.path.isabs(path) or not images_root else os.path.join(images_root, path)
        inputs.extend(["-loop", "1", "-t", str(t_out + 1), "-i", full])
        lab = f"im{idx}"
        fade = (f"fade=t=in:st={t_in}:d=0.15:alpha=1,fade=t=out:st={t_out - 0.15}:d=0.15:alpha=1,"
                if data.get("animacoes") else "")   # padrão clean: aparece/some seco
        rot = (f"rotate={angle}*PI/180:c=none:ow=rotw({angle}*PI/180):oh=roth({angle}*PI/180),"
               if angle else "")   # foto inclinada (estilo referencia_imagens_inclinadas)
        fc.append(f"[{idx}:v]scale={width}:-1,format=rgba,{rot}{fade}setpts=PTS-STARTPTS[{lab}]")
        fc.append(f"[{last}][{lab}]overlay=x={x_expr}:y={y_expr}:"
                  f"enable='between(t,{t_in},{t_out})':eof_action=pass[o{idx}]")
        last = f"o{idx}"; idx += 1
    for ov in data.get("sobreposicoes", []):
        t, files = ov["tipo"], ov["arquivos"]
        if t == "imagem":
            x = f"W*{ov['x']}" if "x" in ov else "(W-w)/2"
            add_image(files[0], int(W * ov.get("largura", 0.62)), x, f"H*{ov.get('y', 0.18)}",
                      ov["de"], ov["ate"])
        elif t == "lado_a_lado":
            for k, f in enumerate(files[:2]):
                add_image(f, int(W * 0.46), f"W*{0.03 + 0.48 * k}", f"H*{ov.get('y', 0.2)}",
                          ov["de"] + 0.25 * k, ov["ate"])
        elif t == "avaliacoes":
            step = ov.get("intervalo", 0.7)
            for k, f in enumerate(files):
                t_in = ov["de"] + step * k
                add_image(f, int(W * 0.84), "(W-w)/2", f"H*{0.10 + 0.13 * k}", t_in, ov["ate"])
                if ov.get("toque"):   # som só quando o Eduardo pedir
                    taps.append((t_in, snd_path(ov.get("som", "toque"))))
        elif t == "apontado":
            # 1 imagem por ponto: {"arquivos":[...], "pontos":[{"x":0.03,"y":0.05,"de":0.1,"angulo":-7}, ...],
            #   "largura":0.42, "ate":3.5, "som":"gota"}  -> foto inclinada entra seca, com som em cada uma
            for f, p in zip(files, ov["pontos"]):
                add_image(f, int(W * p.get("largura", ov.get("largura", 0.42))), f"W*{p['x']}", f"H*{p['y']}",
                          p["de"], p.get("ate", ov["ate"]), p.get("angulo", ov.get("angulo", 0)))
                if ov.get("som"):
                    taps.append((p["de"], snd_path(ov["som"])))
        elif t == "gancho_falso":
            # 1 imagem por "falso" falado; aparecem uma a uma (1ª à direita, 2ª à esquerda...) e ficam juntas
            ts = ov["tempos"]; n = len(files); wfrac = ov.get("largura", min(0.40, 0.88 / n))
            xs = [0.5 + 0.02, 0.5 - 0.02 - wfrac] if n == 2 else [0.06 + k * (0.88 / n) for k in range(n)]
            for k, f in enumerate(files):
                add_image(f, int(W * wfrac), f"W*{xs[k]}", f"H*{ov.get('y', 0.04)}", ts[k], ov["ate"])
        if ov.get("toque") and t not in ("avaliacoes", "apontado"):
            taps.append((ov["de"], snd_path(ov.get("som", "toque"))))
    # título-gancho
    tit = data.get("titulo") or {}
    if tit.get("texto"):   # REGRA FIXA (Eduardo): headline nunca termina com ponto final
        tit["texto"] = re.sub(r"[\s.…]+$", "", tit["texto"].strip())
    if tit.get("texto") and tit.get("ativo", True):
        tx = tit.get("x")   # centro horizontal escolhido pela pessoa (0..1); None = centralizado
        emoji = tit.get("emoji", emoji_da_headline(tit["texto"]))   # "cuidado" -> ⚠️ automático
        if emoji:
            png = os.path.splitext(out)[0] + "_titulo.png"
            wpx = titulo_png(tit["texto"], emoji, font, tit.get("tamanho", 66), png)
            xe = "(W-w)/2" if tx is None else f"max(0,min(W-w,W*{tx}-w/2))"
            add_image(png, wpx, xe, f"H*{tit.get('y', 0.60)}-20", 0, tit.get("ate", 6))
        else:
            fc.append(f"[{last}]drawtext=fontfile={font}:text='{esc_text(wrap(tit['texto']))}':"
                      f"fontsize={tit.get('tamanho', 66)}:fontcolor=white:borderw=3:bordercolor=black@0.6:"
                      f"shadowcolor=black@0.5:shadowx=2:shadowy=3:line_spacing=10:text_align=C:"
                      f"x={'(w-text_w)/2' if tx is None else f'max(0,min(w-text_w,w*{tx}-text_w/2))'}:"
                      f"y=h*{tit.get('y', 0.60)}:enable='lt(t,{tit.get('ate', 6)})'[tt]")
            last = "tt"
    # legenda corrida opcional (palavra a palavra, em blocos de até 3)
    if data.get("legenda_corrida"):
        caps = word_captions(video, data)
        for j in range(0, len(caps), 3):
            grp = caps[j:j + 3]
            txt = esc_text(" ".join(c[2] for c in grp).upper())
            a, b = grp[0][0], grp[-1][1]
            fc.append(f"[{last}]drawtext=fontfile={font}:text='{txt}':fontsize=64:fontcolor=white:"
                      f"borderw=5:bordercolor=black:x=(w-text_w)/2:y=h*0.70:"
                      f"enable='between(t,{a:.3f},{b:.3f})'[c{j}]")
            last = f"c{j}"
    # sons de toque
    alast = alast0
    # REGRA FIXA (Eduardo): toda vez que a pessoa fala "clica/clique/clicar..." toca o mouse-click
    if data.get("click_na_fala", True):
        for t0, t1, w in word_captions(video, data):
            if norm(w).startswith("cliq") or norm(w).startswith("clic"):
                taps.append((max(0.0, t0), snd_path("click")))
    taps = [tp for tp in taps if tp[1]]
    if taps:
        vol = data.get("volume_efeitos", 0.6)
        for k, (t, snd) in enumerate(taps):
            inputs.extend(["-i", snd])
            fc.append(f"[{idx}:a]aformat=sample_rates=44100:channel_layouts=stereo,volume={vol},"
                      f"adelay={int(t * 1000)}:all=1[td{k}]"); idx += 1
        fc.append(f"[{alast0}]" + "".join(f"[td{k}]" for k in range(len(taps))) +
                  f"amix=inputs={len(taps) + 1}:normalize=0:duration=first[am]")
        alast = "am"
    # CAPA 0.1 s no início (sem título, sem som, sem 1.1x) — REGRA FIXA
    capa = data.get("capa")
    if capa is None:
        t0 = data["trechos"][0]["s"] + 0.5
        capa = {"s": t0, "e": t0 + 0.1}
        print("AVISO: plano sem 'capa' -> usando frame automático em", round(t0, 2),
              "s. O certo é o Claude escolher o melhor take e preencher 'capa'.")
    if capa:
        cs, ce = capa["s"], capa["e"]
        csrc = capa.get("fonte", video)
        inputs += ["-ss", f"{cs:.3f}", "-t", f"{ce - cs:.3f}", "-i", csrc]
        tm = TONEMAP_HDR if is_hdr(csrc) else "format=yuv420p,"
        fc.append(f"[{idx}:v]trim=duration={ce - cs:.3f},setpts=PTS-STARTPTS,{tm}"
                  f"scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},setsar=1,fps=30[capv]")
        fc.append(f"anullsrc=r=44100:cl=stereo,atrim=0:{ce - cs:.3f}[capa_a]")
        fc.append(f"[{alast}]aformat=sample_rates=44100:channel_layouts=stereo[mainA]")
        fc.append(f"[capv][capa_a][{last}][mainA]concat=n=2:v=1:a=1[fv][fa]")
        last, alast = "fv", "fa"
    cmd = ["ffmpeg", "-y", *inputs, "-filter_complex", ";".join(fc), "-map", f"[{last}]",
           "-map", f"[{alast}]", "-c:v", "libx264", "-preset", "slow", "-crf", "16",
           # teto de bitrate: o pico do crf 16 travava a reprodução em celular (imagem parava, áudio seguia)
           "-maxrate", "16M", "-bufsize", "32M", "-profile:v", "high", "-level:v", "4.2", "-g", str(FPS * 2),
           "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709", "-color_range", "tv",
           "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", out]
    try:
        run(cmd)
    finally:
        import shutil
        shutil.rmtree(os.path.splitext(out)[0] + "_trechos", ignore_errors=True)
    print(f"ok -> {out} ({duration(out):.1f}s, {os.path.getsize(out)/1e6:.1f} MB)")
    if os.path.getsize(out) > 24.5e6:
        versao_pc(out)

def versao_pc(master, limite_mb=24.0):
    """O envio pro PC aceita até 25 MB. Gera *_pc.mp4 em 2 passes (melhor qualidade possível nesse tamanho).
    O master em alta qualidade continua sendo o arquivo principal (anexar no chat)."""
    d = duration(master); kbps = int(limite_mb * 8192 / d) - 192
    out = master.replace(".mp4", "_pc.mp4"); log = master + ".2pass"
    base = ["ffmpeg", "-y", "-i", master, "-c:v", "libx264", "-preset", "slow", "-b:v", f"{kbps}k",
            "-maxrate", f"{int(kbps*1.5)}k", "-bufsize", f"{kbps*3}k", "-passlogfile", log,
            "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709"]
    run(base + ["-pass", "1", "-an", "-f", "mp4", "/dev/null"])
    run(base + ["-pass", "2", "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", out])
    print(f"versão PC (<25 MB) -> {out} ({os.path.getsize(out)/1e6:.1f} MB, {kbps} kbps)")

# ---------------------------------------------------------------- CLI
if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("etapa", choices=["transcribe", "plan", "render"])
    ap.add_argument("video")
    ap.add_argument("--model", default=None)
    ap.add_argument("--sem-transcricao", action="store_true")
    ap.add_argument("--saida")
    ap.add_argument("--imagens", help="pasta base das imagens das sobreposições")
    ap.add_argument("--surpresa", "--uau", dest="surpresa", action="store_true",
                    help="gera versão ALTERNATIVA abrindo com a reação de surpresa (opcional)")
    a = ap.parse_args()
    if a.etapa == "transcribe":
        transcribe(a.video, a.model)
    elif a.etapa == "plan":
        plan(a.video, use_transcript=not a.sem_transcricao)
    else:
        render(a.video, a.saida, a.imagens, surpresa=a.surpresa)
