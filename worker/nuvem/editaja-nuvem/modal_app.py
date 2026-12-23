"""
EditaJá — worker de edição sob demanda (Modal).

Fluxo:  app (Next.js) --POST /editar {video_id}--> este worker
        worker baixa o bruto do Supabase Storage, roda editor.py (transcribe -> plan -> render),
        sobe o resultado em `editados/` e atualiza a linha em `videos` (status/etapa/progresso).
        A tela da fila acompanha em tempo real pelo Supabase Realtime.

Deploy (uma vez, no Windows): rode ligar-na-nuvem.bat (pacote editaja-nuvem.zip). Ele faz:
    pip install modal ; python -m modal setup
    python -m modal secret create SUPABASE --from-dotenv ../.env   (SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY)
    python -m modal deploy modal_app.py
Depois disso a função "vigiar" roda sozinha a cada 1 min: pega a fila e edita, sem o PC ligado.
Opcional: EDITAJA_WORKER_URL (endpoint "enfileirar") + EDITAJA_WORKER_TOKEN na Vercel para começar na hora.
Custo: só cobra enquanto edita (~US$ 0,01 por vídeo de 1 min) + ~US$ 1/mês do vigia; o plano grátis dá US$ 30/mês.
"""
import json
import os
import re
import pathlib
import subprocess
import sys
import tempfile

import modal

# editor.py e sons: na pasta "editor" ao lado deste arquivo (pacote de deploy) ou em <projeto>/sistema
_AQUI = pathlib.Path(__file__).resolve().parent
SISTEMA = _AQUI / "editor" if (_AQUI / "editor" / "editor.py").exists() else _AQUI.parent.parent / "sistema"

image = (
    modal.Image.debian_slim(python_version="3.12")
    .apt_install("ffmpeg", "fonts-dejavu-core", "fonts-noto-color-emoji", "fonts-inter", "curl")
    .pip_install("faster-whisper==1.2.1", "av==13.1.0", "requests", "numpy", "Pillow", "supabase>=2.4", "fastapi[standard]", "anthropic", "boto3")
    # Whisper large-v3-turbo (português bem melhor que o small antigo), baixado na montagem da imagem
    .run_commands("python -c \"from faster_whisper import WhisperModel as M; "
                  "M('large-v3-turbo', device='cpu', compute_type='int8', download_root='/modelos')\"")
    .add_local_file(str(SISTEMA / "editor.py"), "/editor/editor.py")
    .add_local_dir(str(SISTEMA / "sons"), "/editor/sons")
)

app = modal.App("editaja-worker", image=image)
secret = modal.Secret.from_name("SUPABASE")  # secret criado no site do Modal com esse nome
# Cloudflare R2 (vídeos brutos e editados): secret "R2" com R2_ACCOUNT_ID, R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY, R2_BUCKET
segredos = [secret, modal.Secret.from_name("R2")]

ETAPAS = ["upload", "transcricao", "cortes", "velocidade", "sons", "imagens", "render"]


def _editor_dir():
    """Pasta do editor.py: EDITOR_DIR (PC) se existir; na nuvem, /editor."""
    d = os.environ.get("EDITOR_DIR")
    return d if d and os.path.exists(os.path.join(d, "editor.py")) else "/editor"


def _db():
    from supabase import create_client
    return create_client(os.environ["SUPABASE_URL"], os.environ["SUPABASE_SERVICE_ROLE_KEY"])


# ---------------------------------------------------------------- onde ficam os vídeos
# Caminho no banco começando com "r2:" = arquivo no Cloudflare R2 (chave "<bucket>/<dono>/<id>/arquivo").
# Sem "r2:" = vídeo antigo, no Supabase Storage. Vídeos editados novos vão para o R2 quando ele está configurado.
R2_ATIVO = all(os.environ.get(k) for k in ("R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_BUCKET"))


def _r2():
    import boto3
    from botocore.config import Config
    return boto3.client("s3", endpoint_url=f"https://{os.environ['R2_ACCOUNT_ID']}.r2.cloudflarestorage.com",
                        aws_access_key_id=os.environ["R2_ACCESS_KEY_ID"], aws_secret_access_key=os.environ["R2_SECRET_ACCESS_KEY"],
                        region_name="auto", config=Config(signature_version="s3v4", retries={"max_attempts": 6, "mode": "standard"}))


def _baixar_video(db, bucket, caminho, destino):
    """Baixa o vídeo para o disco (do R2 em partes, sem passar tudo pela memória; ou do Supabase)."""
    if caminho.startswith("r2:"):
        _r2().download_file(os.environ["R2_BUCKET"], f"{bucket}/{caminho[3:]}", destino)
    else:
        with open(destino, "wb") as f:
            f.write(db.storage.from_(bucket).download(caminho))


def _subir_video(db, bucket, caminho, arquivo):
    """Envia o vídeo editado. Devolve o caminho para gravar no banco ("r2:..." quando foi para o R2)."""
    if R2_ATIVO:
        _r2().upload_file(arquivo, os.environ["R2_BUCKET"], f"{bucket}/{caminho}", ExtraArgs={"ContentType": "video/mp4"})
        return "r2:" + caminho
    with open(arquivo, "rb") as f:
        db.storage.from_(bucket).upload(caminho, f.read(), {"content-type": "video/mp4", "upsert": "true"})
    return caminho


def _status(db, video_id, **campos):
    db.table("videos").update(campos).eq("id", video_id).execute()


def _etapa(db, video_id, nome):
    i = ETAPAS.index(nome)
    _status(db, video_id, status="editando", etapa=i, progresso=round(i / len(ETAPAS) * 100, 1))


# ---------------------------------------------------------------- andamento visível na tela Fila
# Faixas do progresso geral (%) por etapa. A tela traduz: etapa 0 preparando, 1 transcrição, 2 cortes,
# 3 montagem, 6 render (progresso >= 96 = finalizando).
FAIXAS = {"preparando": (0, 0, 6), "transcricao": (1, 6, 35), "cortes": (2, 35, 45), "montagem": (3, 45, 50),
          "render": (6, 50, 95), "finalizando": (6, 96, 99)}
LIMITE_ARQUIVO_MB = float(os.environ.get("LIMITE_ARQUIVO_MB") or (4900 if R2_ATIVO else 50))   # por arquivo: R2 = 5 GB por envio simples; Supabase grátis = 50


class _Andamento:
    """Grava etapa e % no banco (no máximo a cada 3 s). Sem medida real, avança sozinho devagar
    pelo tempo esperado da etapa (nunca passa de 90% da faixa); com medida real (ffmpeg), usa ela."""

    def __init__(self, db, video_id):
        import threading
        self.db, self.id = db, video_id
        self.etapa, self.de, self.ate, self.pct = 0, 0.0, 6.0, 0.0
        self.esperado, self.t0, self.gravado, self.ativo = None, 0.0, 0.0, True
        self.lock = threading.Lock()
        threading.Thread(target=self._relogio, daemon=True).start()

    def _gravar(self, forcar=False):
        import time
        if not self.ativo or (not forcar and time.time() - self.gravado < 3):
            return
        self.gravado = time.time()
        try:
            self.db.table("videos").update({"etapa": self.etapa, "progresso": round(self.pct, 1)}).eq("id", self.id) \
                .eq("status", "editando").execute()
        except Exception as e:
            print("andamento não gravado:", e)

    def fase(self, nome, esperado_s=None, de=None, ate=None):
        import time
        with self.lock:
            e, d, a = FAIXAS[nome]
            self.etapa, self.de, self.ate = e, d if de is None else de, a if ate is None else ate
            self.pct = max(self.pct, self.de)
            self.esperado, self.t0 = esperado_s, time.time()
            self._gravar(forcar=True)

    def fracao(self, f):
        with self.lock:
            self.esperado = None   # medida real: para de estimar pelo relógio
            self.pct = max(self.pct, self.de + (self.ate - self.de) * min(max(f, 0.0), 1.0))
            self._gravar()

    def _relogio(self):
        import math, time
        while self.ativo:
            time.sleep(3)
            with self.lock:
                if self.esperado:
                    f = 0.9 * (1 - math.exp(-(time.time() - self.t0) / self.esperado))
                    self.pct = max(self.pct, self.de + (self.ate - self.de) * f)
                    self._gravar()

    def parar(self):
        self.ativo = False


def _ffmpeg_com_progresso(run_original, total_s, ao_progresso):
    """Troca editor.run: o ffmpeg do render principal informa quanto do vídeo já gerou (-progress)."""
    import threading

    def run(cmd):
        if not cmd or cmd[0] != "ffmpeg" or "-filter_complex" not in cmd or not total_s:
            return run_original(cmd)
        cmd2 = [cmd[0], "-progress", "pipe:1", "-nostats", *cmd[1:]]
        p = subprocess.Popen(cmd2, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        err = []
        th = threading.Thread(target=lambda: err.extend(p.stderr), daemon=True)
        th.start()
        for linha in p.stdout:
            if linha.startswith(("out_time_us=", "out_time_ms=")):
                v = linha.split("=", 1)[1].strip()
                if v.isdigit():
                    ao_progresso(int(v) / 1e6 / total_s)
        p.wait(); th.join(timeout=5)
        if p.returncode != 0:
            sys.stderr.write("".join(err)[-4000:])
            raise SystemExit("falhou: ffmpeg")
        return subprocess.CompletedProcess(cmd2, 0, "", "".join(err))
    return run


def _caber_no_limite(editor, saida, versao_pc_original):
    """O armazenamento recusa arquivo acima do limite (erro 413). Se o editado passar, gera uma cópia
    em 2 passes no maior tamanho que cabe (melhor qualidade possível nesse tamanho) e envia ela."""
    limite = LIMITE_ARQUIVO_MB - 3   # folga
    if os.path.getsize(saida) <= limite * 1e6:
        return saida
    versao_pc_original(saida, limite_mb=limite)
    menor = saida.replace(".mp4", "_pc.mp4")
    return menor if os.path.exists(menor) and os.path.getsize(menor) < os.path.getsize(saida) else saida


# ---------------------------------------------------------------- produto: imagens onde a pessoa aponta
# Palavras faladas que chamam cada etiqueta de imagem do produto (comparadas sem acento e sem maiúscula).
GATILHOS = {
    "falso": ("falso", "falsa", "falsos", "falsas", "falsificado", "falsificada", "replica", "pirata", "fake", "imitacao", "paraguai"),
    "original": ("original", "originais", "verdadeiro", "verdadeira", "oficial", "autentico", "autentica", "legitimo", "legitima"),
    "print": ("clica", "clique", "clicar", "loja", "avaliacao", "avaliacoes", "comentario", "comentarios", "estrelas", "vendidos", "vendas", "nota"),
    "detalhe": ("detalhe", "detalhes", "textura", "embalagem", "tampa", "rotulo", "acabamento", "costura", "tecido", "de perto", "olha so", "por dentro"),
    "produto": ("produto", "produtinho", "esse aqui", "essa aqui", "este aqui", "esta aqui", "olha esse", "olha essa"),
}
# Sugestão de lugar por etiqueta (fração da tela 9:16, canto de cima à esquerda da imagem). A pessoa ajusta na Aprovação.
LUGAR = {
    "falso":    [{"x": 0.05, "y": 0.10, "angulo": -7}, {"x": 0.53, "y": 0.10, "angulo": 6}],
    "original": [{"x": 0.53, "y": 0.10, "angulo": 6}, {"x": 0.05, "y": 0.10, "angulo": -7}],
    "produto":  [{"x": 0.53, "y": 0.12, "angulo": 6}, {"x": 0.05, "y": 0.12, "angulo": -6}],
    "detalhe":  [{"x": 0.53, "y": 0.34, "angulo": 5}, {"x": 0.05, "y": 0.34, "angulo": -5}],
    "print":    [{"x": 0.12, "y": 0.10, "angulo": -3}],
}
LARGURA = {"print": 0.76, "detalhe": 0.40}
DURACAO_IMAGEM = 2.0


def _texto_ia(msg):
    """Texto da resposta da IA. O modelo pode devolver primeiro um bloco de RACIOCÍNIO (thinking) e só depois o texto;
    ler só o primeiro bloco quebrava TODAS as chamadas ("'ThinkingBlock' object has no attribute 'text'", achado em
    11/12) e o editor caía sempre na heurística, sem a IA marcar ganchos/CTAs nem ganchos do meio."""
    return "".join(getattr(b, "text", "") for b in (msg.content or []) if getattr(b, "type", "") == "text")


def _sem_acento(t):
    import unicodedata
    t = unicodedata.normalize("NFD", (t or "").lower())
    return re.sub(r"[^a-z0-9 ]", " ", "".join(c for c in t if unicodedata.category(c) != "Mn"))


def _baixar_imagens_produto(db, produto_id, pasta):
    """Baixa só as imagens do produto vinculado. Retorna {rotulo: [{arquivo, id, path}]}."""
    if not produto_id:
        return {}
    por_rotulo = {}
    rows = db.table("produto_imagens").select("*").eq("produto_id", produto_id).order("ordem").execute().data or []
    os.makedirs(pasta, exist_ok=True)
    for r in rows:
        nome = f"{r['id']}{pathlib.Path(r['storage_path']).suffix or '.png'}"
        try:
            with open(os.path.join(pasta, nome), "wb") as f:
                f.write(db.storage.from_("biblioteca").download(r["storage_path"]))
        except Exception as e:
            print("imagem do produto não baixada:", r["storage_path"], e)
            continue
        if nome.lower().endswith((".heic", ".heif", ".avif")):   # o ffmpeg do editor não lê bem: converte para png
            try:
                png = nome.rsplit(".", 1)[0] + ".png"
                subprocess.run(["ffmpeg", "-y", "-i", os.path.join(pasta, nome), os.path.join(pasta, png)], check=True, capture_output=True)
                nome = png
            except Exception:
                continue
        por_rotulo.setdefault(r["rotulo"], []).append({"arquivo": nome, "id": r["id"], "path": r["storage_path"]})
    return por_rotulo


def _sem_ponto(t):
    """Regra fixa: headline NUNCA termina com ponto final (reticências e ponto final saem; ! e ? ficam)."""
    return re.sub(r"[\s.…]+$", "", (t or "").strip())


# ---------------------------------------------------------------- headline automática CURTA (relato de 08/12)
# Antes a headline automática era o gancho falado inteiro ("Quem pagou esse preço nesse relógio da Saint-Germain vai
# dar pulo de ódio, porque ele tá num precinho de final de ano de cair o queixo"): grande demais e só repetia a fala.
# Agora: com ANTHROPIC_API_KEY o Claude escreve uma chamada curta a partir do gancho + produto + benefício;
# sem chave, a heurística pega a ideia principal do gancho (1ª oração, sem a chamada "no carrinho laranja").
HEADLINE_MAX_PALAVRAS = 8
HEADLINE_MAX_CHARS = 48
_ABERTURA_VAZIA = re.compile(r"^(gente|olha|olha só|menina|meninas|mulher|nossa|e|então|entao|aí|ai|tipo|bom|"
                             r"oi|ó|ah)[,!]?\s+", re.I)
_CHAMADA_FIM = re.compile(r"[,\s]*(e\s+)?(aqui\s+|lá\s+|la\s+)?(no|na|do|da)\s+(carrinho( laranja)?|link|bio|"
                          r"loja( oficial)?|tiktok shop)\b.*$", re.I)
_PENDURA_HL = {"e", "de", "do", "da", "dos", "das", "que", "o", "a", "os", "as", "um", "uma", "pra", "para", "com",
               "no", "na", "nos", "nas", "nesse", "nessa", "esse", "essa", "desse", "dessa", "seu", "sua", "meu",
               "minha", "mais", "muito", "por", "pelo", "pela", "em", "se", "mas", "porque", "vai", "tá", "ta",
               "é", "eu", "você", "voce", "quem", "ele", "ela", "num", "numa", "aqui"}


def _limpar_hl(t):
    t = re.sub(r"\s+-\s*", "-", " ".join((t or "").split()))      # "Saint -Germain" (Whisper) -> "Saint-Germain"
    return _sem_ponto(t)


def _headline_heuristica(texto):
    """Ideia principal do gancho, curta: 1ª frase -> 1ª oração (antes de vírgula/"porque"), sem abertura vazia
    ("gente", "olha") e sem a chamada do fim ("aqui no carrinho laranja"); no máximo 8 palavras, sem terminar
    pendurada ("... da", "... que")."""
    t = _limpar_hl(texto)
    if not t:
        return ""
    m = re.match(r"(.+?[.!?…])(\s|$)", t)
    frase = m.group(1) if m else t
    pergunta = frase.rstrip().endswith("?")
    frase = frase.rstrip(" .!?…")
    oracoes = [o.strip() for o in re.split(r",|;|:| porque | até porque | ate porque | pois | só que | so que ", frase) if o.strip()]
    hl = next((o for o in oracoes if len(o.split()) >= 3), oracoes[0] if oracoes else frase)
    hl = _CHAMADA_FIM.sub("", hl).strip() or hl
    hl = _ABERTURA_VAZIA.sub("", hl).strip() or hl
    ws = hl.split()
    if len(ws) > HEADLINE_MAX_PALAVRAS or len(hl) > HEADLINE_MAX_CHARS:
        ws = ws[:HEADLINE_MAX_PALAVRAS]
        while len(" ".join(ws)) > HEADLINE_MAX_CHARS and len(ws) > 3:
            ws.pop()
        pergunta = False
    while len(ws) > 3 and re.sub(r"[^\wà-ú]", "", ws[-1].lower()) in _PENDURA_HL:
        ws.pop()
    hl = " ".join(ws)
    hl = hl[:1].upper() + hl[1:]
    return _sem_ponto(hl + ("?" if pergunta else ""))


def _headlines_ia(ganchos, produto, fala):
    """Uma headline curta para cada gancho, escrita pelo Claude. Devolve lista (mesmo tamanho) ou None."""
    if not os.environ.get("ANTHROPIC_API_KEY") or not ganchos:
        return None
    try:
        import anthropic
        lista = "\n".join(f"{i + 1}. {g}" for i, g in enumerate(ganchos))
        msg = anthropic.Anthropic().messages.create(
            model=os.environ.get("MODELO_IA", "claude-sonnet-5-5"), max_tokens=800,
            messages=[{"role": "user", "content":
                "Você escreve a HEADLINE (texto fixo na tela, no topo) de vídeos de TikTok Shop.\n"
                f"Produto: {produto or 'não informado'}\n"
                f"Fala do vídeo (contexto, benefícios reais): {fala[:2000]}\n\n"
                f"Ganchos falados (um vídeo para cada):\n{lista}\n\n"
                "Para CADA gancho, escreva uma headline que combine com ele: curta (3 a 7 palavras, no máximo "
                f"{HEADLINE_MAX_CHARS} caracteres), que desperte curiosidade ou mostre o benefício/oferta. NÃO copie "
                "nem transcreva a fala; resuma a ideia do gancho com o produto/benefício. Não invente preço, desconto "
                "ou fato que não está na fala. Não termine com ponto final. Sem emoji e sem hashtag. Se o gancho "
                "falar de cuidado/alerta, mantenha a palavra 'cuidado'. Português do Brasil.\n"
                "Responda só JSON: {\"headlines\": [\"...\", ...]} na mesma ordem dos ganchos."}])
        txt = _texto_ia(msg)
        hs = json.loads(txt[txt.index("{"): txt.rindex("}") + 1]).get("headlines") or []
        hs = [_limpar_hl(h)[:HEADLINE_MAX_CHARS + 12] for h in hs]
        if len(hs) == len(ganchos) and all(hs):
            return hs
    except Exception as e:
        print("headline por IA falhou:", e)
    return None


def _headlines(ganchos, produto="", fala=""):
    """Headlines automáticas curtas, uma por gancho (IA se houver chave; senão heurística). Nunca com ponto final."""
    ganchos = [g for g in ganchos if (g or "").strip()]
    hs = _headlines_ia(ganchos, produto, fala) or [_headline_heuristica(g) for g in ganchos]
    return [_sem_ponto(h) for h in hs]


def _tempo_final(trechos, t_bruto, vel):
    """Converte um instante do bruto para o instante no vídeo final (depois dos cortes e da velocidade)."""
    acc = 0.0
    for sg in trechos:
        if sg["s"] <= t_bruto <= sg["e"]:
            return (acc + t_bruto - sg["s"]) / vel
        acc += sg["e"] - sg["s"]
    return None


def _palavras_produto(produto):
    """Nome e palavras-chave do produto, sem acento (ex.: "Sérum Facial" -> "serum facial", "serum")."""
    out = set()
    for w in list(produto.get("palavras") or []) + [produto.get("nome") or ""]:
        w = " ".join(_sem_acento(w).split())
        if len(w) >= 3:
            out.add(w)
        for parte in w.split():
            if len(parte) >= 4 and parte not in ("para", "com", "kit", "novo", "nova"):
                out.add(parte)
    return out


# Categorias criadas pela pessoa (tabela categorias_imagem): lugar e tamanho escolhidos na tela de Produtos.
LUGAR_CATEGORIA = {
    "direita":  [{"x": 0.53, "y": 0.12, "angulo": 6}, {"x": 0.05, "y": 0.12, "angulo": -6}],
    "esquerda": [{"x": 0.05, "y": 0.12, "angulo": -6}, {"x": 0.53, "y": 0.12, "angulo": 6}],
    "centro":   [{"x": None, "y": 0.26, "angulo": -4}],   # x = centralizado pela largura
}
LARGURA_CATEGORIA = {"pequena": 0.32, "media": 0.42, "grande": 0.60}


def _carregar_categorias(db, owner_id):
    """Categorias de imagem personalizadas da conta. Cada uma: {id, nome, gatilhos[], lugar, tamanho, duracao, reserva}."""
    try:
        rows = db.table("categorias_imagem").select("*").eq("owner_id", owner_id).execute().data or []
    except Exception as e:   # tabela ainda não criada (migration 013): segue só com as etiquetas fixas
        print("categorias personalizadas indisponíveis:", e)
        return []
    out = []
    for r in rows:
        gat = [" ".join(_sem_acento(g).split()) for g in (r.get("gatilhos") or [])]
        gat = [g for g in gat if g]
        if gat:
            out.append(dict(r, gatilhos=gat))
    return out


def _gatilhos_falados(palavras, frases, produto, categorias=()):
    """Lista (t_bruto, rotulo, gatilho) de cada gatilho falado, usando o tempo da PALAVRA (não da frase).
    Frases das categorias personalizadas têm prioridade e, entre todas, a frase mais longa ganha
    (ex.: "compre aqui na loja oficial" chama a categoria "Oficial", e o "loja" de dentro dela não chama o Print)."""
    tokens = [(w["s"], _sem_acento(w.get("w", "")).strip()) for w in (palavras or []) if _sem_acento(w.get("w", "")).strip()]
    if not tokens:   # transcrição sem palavras: usa o começo de cada frase
        tokens = [(f["s"], _sem_acento(f["texto"]).strip()) for f in frases]
    # cada token pode ter mais de uma palavra (ex.: "olha so"): trabalha palavra a palavra
    seq = []
    for t, w in tokens:
        for parte in w.split():
            seq.append((t, parte))
    cands = []   # (prioridade, n_palavras, rotulo, gatilho, lista de palavras)
    for c in categorias or []:
        for g in c["gatilhos"]:
            cands.append((0, len(g.split()), c["id"], g, g.split()))
    fixos = {r: tuple(ws) for r, ws in GATILHOS.items()}
    fixos["produto"] = tuple(fixos["produto"]) + tuple(_palavras_produto(produto))
    for rot, ws in fixos.items():
        for g in ws:
            cands.append((1, len(g.split()), rot, g, g.split()))
    cands.sort(key=lambda x: (x[0], -x[1]))
    achados, i = [], 0
    while i < len(seq):
        for _, n, rot, g, partes in cands:
            if [w for _, w in seq[i:i + n]] == partes:
                achados.append((seq[i][0], rot, g))
                i += n
                break
        else:
            i += 1
    return achados


def _sugerir_imagens(trechos, palavras, frases, imagens, produto, vel, categorias=()):
    """Sugere 1 imagem por gatilho falado (tempo no vídeo FINAL), no lugar padrão da etiqueta/categoria.
    Cada item: {id, rotulo, imagem_id, path, arquivo, de, ate, x, y, largura, angulo, motivo}."""
    if not imagens:
        return []
    cat = {c["id"]: c for c in categorias or []}

    def lista(rot):
        if imagens.get(rot):
            return imagens[rot]
        if rot in cat:   # categoria sem imagem neste produto: usa a etiqueta reserva escolhida (ex.: Produto)
            return lista(cat[rot]["reserva"]) if cat[rot].get("reserva") else []
        if rot == "produto":
            return imagens.get("original") or []
        if rot == "original":
            return imagens.get("produto") or []
        return []

    def lugares(rot):
        if rot in cat:
            larg = LARGURA_CATEGORIA.get(cat[rot].get("tamanho"), 0.42)
            ops = LUGAR_CATEGORIA.get(cat[rot].get("lugar"), LUGAR_CATEGORIA["direita"])
            return [dict(l, x=round((1 - larg) / 2, 3) if l["x"] is None else l["x"]) for l in ops], larg
        return LUGAR.get(rot, LUGAR["produto"]), LARGURA.get(rot, 0.42)

    def duracao(rot):
        try:
            return max(0.5, min(8.0, float(cat[rot].get("duracao") or DURACAO_IMAGEM))) if rot in cat else DURACAO_IMAGEM
        except (TypeError, ValueError):
            return DURACAO_IMAGEM

    itens, usados, ultimo = [], {}, {}
    for t, rot, g in _gatilhos_falados(palavras, frases, produto, categorias):
        imgs = lista(rot)
        if not imgs:
            continue
        de = _tempo_final(trechos, t + 0.02, vel)
        if de is None:   # essa fala foi cortada
            continue
        # "falso, falso" = 2 imagens seguidas; nos outros, a mesma etiqueta não repete em menos de 3 s
        if rot != "falso" and de - ultimo.get(rot, -99) < 3.0:
            continue
        if rot == "falso" and de - ultimo.get(rot, -99) < 0.25:
            continue
        k = usados.get(rot, 0); usados[rot] = k + 1; ultimo[rot] = de
        img = imgs[k % len(imgs)]
        opcoes_lugar, largura = lugares(rot)
        opcoes_lugar = opcoes_lugar[k % len(opcoes_lugar):] + opcoes_lugar[:k % len(opcoes_lugar)]
        ativas = [i for i in itens if i["ate"] > de]
        def ocupado(l):
            return [i for i in ativas if abs(i["x"] - l["x"]) < 0.3 and abs(i["y"] - l["y"]) < 0.2]
        lug = next((l for l in opcoes_lugar if not ocupado(l)), opcoes_lugar[0])
        for i in ocupado(lug):   # sem lugar livre: a imagem anterior sai quando a nova entra
            i["ate"] = round(de, 2)
        mm, ss = divmod(int(de), 60)
        nome = f" ({cat[rot]['nome']})" if rot in cat else ""
        itens.append({"id": f"i{len(itens) + 1}", "rotulo": rot, "imagem_id": img["id"], "path": img["path"], "arquivo": img["arquivo"],
                      "de": round(de, 2), "ate": round(de + duracao(rot), 2), "x": lug["x"], "y": lug["y"],
                      "largura": largura, "angulo": lug["angulo"],
                      "motivo": f"Você falou “{g}” em {mm}:{ss:02d}{nome}"})
    # imagens lado a lado (ex.: "falso, falso") ficam juntas até a última sair
    for a in itens:
        for b in itens:
            if a is not b and a["rotulo"] == b["rotulo"] == "falso" and 0 < b["de"] - a["de"] < 1.2:
                a["ate"] = max(a["ate"], b["ate"])
    # uma imagem de "Produto" que não foi chamada por nenhuma fala: sugere logo depois do gancho (a pessoa pode tirar)
    if lista("produto") and not any(i["rotulo"] in ("produto", "original") or i["rotulo"] in cat for i in itens):
        t0 = next((f["s"] for f in frases[1:] if _tempo_final(trechos, f["s"] + 0.05, vel) is not None), None)
        de = _tempo_final(trechos, t0 + 0.05, vel) if t0 is not None else None
        if de is not None:
            img = lista("produto")[0]; lug = LUGAR["produto"][0]
            itens.append({"id": f"i{len(itens) + 1}", "rotulo": "produto", "imagem_id": img["id"], "path": img["path"], "arquivo": img["arquivo"],
                          "de": round(de, 2), "ate": round(de + DURACAO_IMAGEM, 2), "x": lug["x"], "y": lug["y"], "largura": 0.42,
                          "angulo": lug["angulo"], "motivo": "Sugestão: você não falou o nome do produto, então coloquei depois do gancho"})
    return sorted(itens, key=lambda i: i["de"])


def _ajustadas(itens, imagens):
    """Imagens que a pessoa posicionou na Aprovação: liga cada uma ao arquivo baixado (pelo id da imagem)."""
    por_id = {img["id"]: img for imgs in imagens.values() for img in imgs}
    out = []
    for i in itens or []:
        img = por_id.get(i.get("imagem_id"))
        if img and i.get("de") is not None:
            out.append(dict(i, arquivo=img["arquivo"], path=img["path"]))
    return out


def _sobreposicoes(itens):
    """Formato do editor.py: foto inclinada entra seca, sem animação, com som de bolha em cada uma."""
    if not itens:
        return []
    return [{"tipo": "apontado", "arquivos": [i["arquivo"] for i in itens], "som": "gota", "largura": 0.42,
             "pontos": [{"x": float(i["x"]), "y": float(i["y"]), "de": float(i["de"]), "ate": float(i["ate"]),
                         "angulo": float(i.get("angulo", 0)), "largura": float(i.get("largura", 0.42))} for i in itens],
             "ate": max(float(i["ate"]) for i in itens)}]


# ---------------------------------------------------------------- hooks × CTAs (só o que foi FALADO no vídeo)
PALAVRAS_CTA = ("link", "carrinho", "clica", "clique", "compra", "comenta", "garante", "corre", "segue", "bio",
                "aproveita", "promoção", "promocao", "desconto", "cupom", "frete", "pega o seu", "pega a sua")
# chamada para comprar, com limite de palavra ("segue" não casa com "consegue", "corre" não casa com "correto")
_RE_CTA = re.compile(
    r"\b(link|carrinho|clica|clique|clicar|compra|compre|comprar|comenta|comente|garante|garanta|garantir|corre|"
    r"segue|siga|bio|aproveita|aproveite|aproveitar|promoção|promocao|desconto|cupom|frete|pega o seu|pega a sua|"
    r"pega já|pede o seu|pede a sua|peça|peca o seu|não perde|nao perde|não deixa pra|nao deixa pra|esgota|esgotar|"
    r"estoque|oferta|loja|toca aqui|toque aqui|lá embaixo|la embaixo|aqui embaixo|vou deixar)\b")
PAUSA_ENTRE_TAKES = 1.3   # pausa (s) que separa duas tentativas/alternativas gravadas no mesmo bruto
MAX_ALTERNATIVAS = int(os.environ.get("MAX_ALTERNATIVAS", "20"))   # teto de segurança de ganchos (e de CTAs) achados sozinhos


def _casar_texto(frases, texto):
    """Acha o trecho (s, e) da fala mais parecido com o texto informado pelo usuário."""
    import difflib
    alvo = texto.lower().split()
    melhor, faixa = 0.0, None
    for i in range(len(frases)):
        for j in range(i, min(i + 4, len(frases))):
            cand = " ".join(f["texto"] for f in frases[i:j + 1]).lower().split()
            r = difflib.SequenceMatcher(None, alvo, cand).ratio()
            if r > melhor:
                melhor, faixa = r, (frases[i]["s"], frases[j]["e"])
    return faixa if melhor >= 0.45 else None


CONECTIVOS_INICIO = ("e ", "e,", "então", "entao", "mas ", "porque", "aí", "ai ", "só que", "so que", "tipo",
                     "inclusive", "além", "alem", "também", "tambem", "isso ", "por isso", "e aí", "e ai", "sem contar")
PENDURADA_FIM = ("então", "entao", "e", "mas", "que", "porque", "aí", "ai", "pra", "para", "de", "o", "a", "no", "na",
                 "com", "um", "uma", "do", "da", "esse", "essa", "dele", "dela", "seu", "sua")
ABERTURAS = ("gente", "olha", "você", "voce", "vocês", "voces", "se você", "se voce", "para tudo", "pára tudo", "quer",
             "sabe", "imagina", "socorro", "nossa", "menina", "mulher", "meninas", "atenção", "atencao", "cuidado",
             "não compre", "nao compre", "corre", "achei", "olha só", "olha isso", "eu não", "eu nao", "chegou",
             "finalmente", "pare", "pera", "uau", "que loucura", "eu precisava", "tá vendo", "ta vendo", "isso aqui",
             "esse aqui", "essa aqui", "quem", "qual", "como")
MAX_GANCHO_S = 25.0     # um gancho alternativo dura no máximo isso (antes 8 s: ganchos mais longos não eram achados)


def _continua(texto_anterior, texto_seguinte, pausa):
    """A fala seguinte é a CONTINUAÇÃO da anterior (não um take alternativo)?
    - a anterior terminou pendurada ("... e esgota. Então", "... com") e a pausa não é enorme;
    - ou a seguinte começa com conectivo ("E difícil de ele não gostar?") logo depois (< 1,6 s).
    Antes, frase sem pontuação já colava na seguinte: em vídeo longo isso grudava os 5 ganchos num bloco só."""
    ant = texto_anterior.strip().lower()
    ultima = re.sub(r"[^\wà-ú]", "", ant.split()[-1]) if ant.split() else ""
    if ultima in PENDURADA_FIM and pausa < 4.0:
        return True
    if not re.search(r"[.?!…]$", ant) and pausa < 1.8:
        return True
    return pausa < 1.6 and texto_seguinte.strip().lower().startswith(CONECTIVOS_INICIO)


def _blocos(frases, pausa=PAUSA_ENTRE_TAKES):
    """Junta frases separadas por pausas curtas, e frases que continuam a anterior. Cada bloco = um take completo."""
    out = []
    for f in frases:
        if out and (f["s"] - out[-1]["e"] < pausa or _continua(out[-1]["texto"], f["texto"], f["s"] - out[-1]["e"])):
            t = f["texto"]
            if not re.search(r"[.?!]$", out[-1]["texto"].strip()):
                t = t[:1].lower() + t[1:]   # "... Então corre" e não "Então Corre"
            out[-1]["e"] = f["e"]; out[-1]["texto"] += " " + t; out[-1]["n"] += 1
        else:
            out.append({"s": f["s"], "e": f["e"], "texto": f["texto"], "n": 1})
    return out


def _parecidos(a, b):
    import difflib
    return difflib.SequenceMatcher(None, a.lower().split(), b.lower().split()).ratio() >= 0.75


def _sem_retakes(blocos):
    """Tentativa repetida (quase igual à seguinte) não é alternativa: fica só a última."""
    return [b for i, b in enumerate(blocos) if not (i + 1 < len(blocos) and _parecidos(b["texto"], blocos[i + 1]["texto"]))]


def _tem_cta(texto):
    return bool(_RE_CTA.search(texto.lower()))


def _rad(texto):
    """Palavras com sentido do texto (sem acento, 5 primeiras letras)."""
    import unicodedata
    t = unicodedata.normalize("NFD", texto.lower())
    t = "".join(c for c in t if unicodedata.category(c) != "Mn")
    vazias = {"para", "pela", "pelo", "esse", "essa", "esses", "essas", "isso", "aqui", "voce", "voces", "muito", "muita",
              "mais", "como", "quando", "porque", "entao", "tambem", "gente", "tipo", "assim", "agora", "tudo", "nada",
              "coisa", "ainda", "estou", "esta", "estao", "minha", "meus", "minhas", "seus", "suas", "dele", "dela",
              "tenho", "temos", "fazer", "sobre", "olha", "nossa", "aquele", "aquela", "eles", "elas", "mesmo", "mesma"}
    return {w[:5] for w in re.findall(r"[a-z0-9]+", t) if len(w) >= 4 and w not in vazias}


def _abre(texto):
    t = texto.strip().lower()
    return t.startswith(ABERTURAS) or t.rstrip().endswith("?")


def _dividir_ctas(b, frases):
    """Duas CTAs gravadas com pausa curta viram um bloco só ("...no carrinho laranja. Tem coisa que a gente nem
    questiona... garante os seus"). Divide o bloco depois de cada frase que FECHA uma chamada, quando o resto
    também tem chamada própria."""
    fs = [f for f in frases if f["s"] >= b["s"] - 0.01 and f["e"] <= b["e"] + 0.01]
    partes, cur = [], []
    for k, f in enumerate(fs):
        cur.append(f)
        resto = fs[k + 1:]
        if (_tem_cta(" ".join(x["texto"] for x in cur)) and resto and _tem_cta(" ".join(x["texto"] for x in resto))
                and resto[0]["s"] - f["e"] >= 0.6 and not resto[0]["texto"].strip().lower().startswith(CONECTIVOS_INICIO)
                and sum(len(x["texto"].split()) for x in resto) >= 8 and re.search(r"[.!?]$", f["texto"].strip())):
            partes.append(cur); cur = []
    if cur:
        partes.append(cur)
    return [{"s": p[0]["s"], "e": p[-1]["e"], "texto": " ".join(x["texto"] for x in p), "n": len(p)} for p in partes]


MAX_CTA_S = 25.0      # uma CTA alternativa dura no máximo isso


def _takes_curtos(fs, pausa=0.7):
    """Quebra uma fala comprida em takes menores: nova parte depois de frase terminada (. ? !) com pausa >= 0,7 s,
    ou de qualquer pausa >= 1,2 s."""
    out = []
    for f in fs:
        if out:
            ant = out[-1]; gap = f["s"] - ant["e"]
            if gap >= 1.2 or (gap >= pausa and re.search(r"[.?!…]$", ant["texto"].strip())):
                out.append({"s": f["s"], "e": f["e"], "texto": f["texto"], "n": 1}); continue
            ant["e"] = f["e"]; ant["texto"] += " " + f["texto"]; ant["n"] += 1
        else:
            out.append({"s": f["s"], "e": f["e"], "texto": f["texto"], "n": 1})
    return out


def _ctas_do_final(bl, frases, duracao):
    """CTAs = takes do FIM com chamada (carrinho, garante, aproveita...). Devolve (ctas, índice do 1º bloco de CTA).
    Relato de 08/12 (vídeo de 213 s com 5 ganchos e 0 CTAs): o corpo e as CTAs ficaram num bloco só (pausas curtas
    entre elas) que começava ANTES da metade do vídeo, e a regra antiga parava ali sem olhar dentro do bloco. Agora:
    - fechamento curto sem chamada no fim ("beijo", "tchau", som) é pulado;
    - bloco comprido (corpo + CTAs colados) é quebrado em takes menores e as CTAs são tiradas do final dele."""
    ctas, k, i, pulos = [], len(bl), len(bl) - 1, 0
    while i > 0 and pulos < 2 and not _tem_cta(bl[i]["texto"]) and len(bl[i]["texto"].split()) <= 6:
        i -= 1; pulos += 1
    while i > 0:
        b = bl[i]
        if b["e"] < duracao * 0.5 or not _tem_cta(b["texto"]):
            break
        if b["e"] - b["s"] > MAX_CTA_S or b["s"] < duracao * 0.5:
            fs = [f for f in frases if f["s"] >= b["s"] - 0.01 and f["e"] <= b["e"] + 0.01]
            partes = _takes_curtos(fs)
            j = len(partes) - 1
            if j > 0 and not _tem_cta(partes[j]["texto"]) and len(partes[j]["texto"].split()) <= 6:
                j -= 1
            achou = []
            while j > 0:   # a parte 0 é sempre corpo
                p = partes[j]
                if p["s"] < duracao * 0.5 or p["e"] - p["s"] > MAX_CTA_S or not _tem_cta(p["texto"]):
                    break
                achou[:0] = _dividir_ctas(p, frases); j -= 1
            ctas[:0] = achou
            break           # o que vem antes deste bloco é corpo
        ctas[:0] = _dividir_ctas(b, frases)
        k = i; i -= 1
    return ctas, k


def _heuristica_hooks_ctas(frases, duracao):
    """Sem IA. Jeito que as pessoas gravam: [gancho 1][gancho 2]...[corpo do vídeo][CTA 1][CTA 2]...
    - takes = falas separadas por pausa longa (>= 1,3 s), sem colar frase só porque não tem pontuação;
    - CTAs = takes do final com palavra de chamada (carrinho, link, garante...), divididas quando duas ficaram coladas;
    - ganchos = takes do começo (até ~25 s cada) que REABREM o vídeo: parecidos com o 1º gancho (mesmo produto/
      assunto) ou com cara de abertura (pergunta, "gente", "você", "olha"...). Para no primeiro take que CONTINUA a
      fala (começa com "e/então/aí/inclusive..." ou não lembra o gancho) = começo do corpo.
    Na dúvida, devolve 1 de cada (nada inventado)."""
    bl = _blocos(frases)
    curta = lambda x: [dict(x)] if x and x["e"] - x["s"] <= MAX_GANCHO_S else []
    if len(bl) < 2:
        return curta(frases[0]), []
    # ---- CTAs (de trás para frente)
    ctas, k = _ctas_do_final(bl, frases, duracao)
    ctas = _sem_retakes(ctas)[:MAX_ALTERNATIVAS]
    resto = bl[:k]                      # tudo antes das CTAs: ganchos + corpo
    # ---- ganchos (do começo)
    hooks = []
    if resto:
        h0 = resto[0]
        hooks = [h0] if h0["e"] - h0["s"] <= MAX_GANCHO_S else []
        assunto = set(_rad(h0["texto"]))      # palavras com sentido dos ganchos já achados
        for b in resto[1:]:
            if not hooks or b["s"] > duracao * 0.6 or b["e"] - b["s"] > MAX_GANCHO_S:
                break
            t = b["texto"].strip().lower()
            if t.startswith(CONECTIVOS_INICIO):
                break                   # continua a fala anterior: começou o corpo
            rb = _rad(b["texto"])
            parecido = len(rb & assunto) >= 2     # reabre o mesmo assunto (produto + ângulo do gancho)
            if not (parecido or (_abre(b["texto"]) and rb & assunto)):
                break
            if b.get("n", 1) >= 3:
                # gancho alternativo é uma fala curta (1 ou 2 frases) e para. 3+ frases seguidas = começou o corpo
                # (11/12: "Eu sou uma fã da Saint Germain... minha última comprinha... é esse modelo..." virava gancho
                # só porque repetia o nome da marca)
                break
            hooks.append(b); assunto |= rb
        hooks = _sem_retakes(hooks)[:MAX_ALTERNATIVAS]
        corpo = resto[len(hooks):] if hooks else resto
        corpo_s = sum(b["e"] - b["s"] for b in corpo)
        if len(hooks) > 1 and (not corpo or corpo_s < 2.5):
            # sem corpo depois: não dá para afirmar que são ganchos alternativos (vídeo curto, frases seguidas)
            hooks = hooks[:1]
        if len(hooks) > 1 and len(hooks) >= len(resto) - 1 and corpo_s < 2 * max(h["e"] - h["s"] for h in hooks):
            hooks = hooks[:1]
    if len(hooks) <= 1:                    # um gancho só: mostra a primeira frase falada (se curta), sem variações
        hooks = curta(hooks[0]) if hooks else curta(frases[0])
    for x in hooks + ctas:
        x.pop("n", None)
    return hooks, ctas


def _detectar_bruto(frases, duracao):
    """Marca ganchos (início) e CTAs (final) usando SÓ a transcrição do vídeo. Retorna (hooks, ctas, fonte).
    Com ANTHROPIC_API_KEY o Claude lê a fala (com as pausas, que mostram onde a pessoa recomeçou); sem chave,
    heurística por pausas/assunto. Só devolve mais de 1 quando a pessoa realmente gravou alternativas."""
    if not frases:
        return [], [], "sem_fala"
    if os.environ.get("ANTHROPIC_API_KEY"):
        try:
            import anthropic
            linhas = []
            for i, f in enumerate(frases):
                pausa = f["s"] - frases[i - 1]["e"] if i else f["s"]
                linhas.append((f"   [pausa {pausa:.1f}s]\n" if pausa >= 1.0 else "") + f"{i}: [{f['s']:.1f}-{f['e']:.1f}] {f['texto']}")
            msg = anthropic.Anthropic().messages.create(
                model=os.environ.get("MODELO_IA", "claude-sonnet-5-5"), max_tokens=4000,
                messages=[{"role": "user", "content":
                    f"Transcrição de um vídeo BRUTO de TikTok Shop ({duracao:.0f} s, sem edição), uma frase por linha "
                    "(índice: [início-fim] texto). As pausas longas aparecem como [pausa Xs].\n"
                    "Quase sempre a pessoa grava assim: VÁRIOS GANCHOS ALTERNATIVOS no começo (aberturas diferentes, "
                    "cada uma com 1 a 4 frases, separadas por pausa; só uma vai ao ar), depois o CORPO (uma fala "
                    "contínua mostrando o produto) e no fim VÁRIAS CTAs ALTERNATIVAS (chamadas diferentes para comprar, "
                    "ex.: 'garante o seu no carrinho laranja').\n"
                    "Em vídeo longo pode haver 5 ou mais ganchos e 5 ou mais CTAs: marque TODOS. Um gancho termina "
                    "onde a pessoa para e recomeça a abertura com outras palavras; o corpo começa quando ela passa a "
                    "explicar o produto sem recomeçar.\n"
                    "Regras: use só índices desta transcrição; não invente nada. Tentativa errada/abandonada da MESMA "
                    "ideia (errou, fez som, refez, mesmo com palavras diferentes) NÃO é alternativa: marque só a última. "
                    "Frase que recomeça igual a outra ('Tá tão barato que...' duas vezes) é a mesma frase regravada: "
                    "só a última. Chamada para comprar ('vou deixar no carrinho laranja', 'clica no link', 'garante o "
                    "seu') é CTA e NUNCA gancho. Gancho e CTA terminam no fim da frase, nunca no meio. "
                    "Gancho ou CTA pode ocupar várias frases seguidas: devolva o intervalo [i_ini, i_fim]. Frase do "
                    "corpo não é gancho nem CTA. Se não houver CTA falada, lista vazia.\n"
                    "Responda só JSON: {\"hooks\": [[i_ini, i_fim], ...], \"ctas\": [[i_ini, i_fim], ...]}\n\n"
                    + "\n".join(linhas)}])
            txt = _texto_ia(msg)
            d = json.loads(txt[txt.index("{"): txt.rindex("}") + 1])
            ok = lambda x: isinstance(x, list) and len(x) == 2 and 0 <= int(x[0]) <= int(x[1]) < len(frases)
            faixa = lambda a, b: {"texto": " ".join(f["texto"] for f in frases[a:b + 1]), "s": frases[a]["s"], "e": frases[b]["e"]}
            hooks = [faixa(int(x[0]), int(x[1])) for x in d.get("hooks", []) if ok(x)][:MAX_ALTERNATIVAS]
            ctas = [faixa(int(x[0]), int(x[1])) for x in d.get("ctas", []) if ok(x)][:MAX_ALTERNATIVAS]
            # chamada para comprar gravada na 2ª metade é CTA, nunca gancho (11/12: "vou deixar no carrinho laranja"
            # foi parar no começo do vídeo)
            viram_cta = [h for h in hooks if h["s"] > duracao * 0.5 and _RE_CTA_FORTE.search(h["texto"].lower())]
            hooks = [h for h in hooks if h not in viram_cta]
            ctas = sorted(ctas + [h for h in viram_cta if not any(h["s"] < c["e"] and h["e"] > c["s"] for c in ctas)],
                          key=lambda x: x["s"])
            if hooks and not ctas:
                # IA não marcou CTA: confere pelas pausas/palavras de chamada (CTA colada no corpo passa batido)
                _h, ctas = _heuristica_hooks_ctas(frases, duracao)
                ctas = [c for c in ctas if c["s"] > max(h["e"] for h in hooks)]
            if hooks or ctas:
                return hooks, ctas, "ia"
        except Exception as e:  # cai na heurística
            print("detecção por IA falhou:", e)
    h, c = _heuristica_hooks_ctas(frases, duracao)
    return h, c, "pausas"


def _detectar_hooks_ctas(frases, duracao):
    """Detecção + "fica a última tentativa" (zonas). É o que a prévia de Hooks e CTAs mostra e o que a edição usa."""
    h, c, fonte = _detectar_bruto(frases, duracao)
    if h or c:
        h, c = _normalizar(frases, h, c, duracao)
    return h, c, fonte


def _subtrair(trechos, faixas):
    """Tira dos trechos as faixas de gancho/CTA (recorta em vez de jogar o trecho inteiro fora)."""
    out = []
    for t in trechos:
        partes = [(t["s"], t["e"])]
        for s, e in faixas:
            nova = []
            for a, b in partes:
                if e <= a or s >= b:
                    nova.append((a, b)); continue
                if s - a > 0.15: nova.append((a, s))
                if b - e > 0.15: nova.append((e, b))
            partes = nova
        out += [dict(t, s=round(a, 3), e=round(b, 3)) for a, b in partes]
    return out


FOLGA_INI, FOLGA_FIM = 0.08, 0.15   # nunca cortar o começo/fim das sílabas do gancho ou da CTA


def _dentro(trechos, s, e):
    return [dict(t, s=max(t["s"], s), e=min(t["e"], e)) for t in trechos if t["s"] < e and t["e"] > s]


def _faixa(trechos, x, total, removidos=(), frases=None):
    """Trechos de um gancho/CTA, do jeito que o plano cortou (sem respiros e SEM as tentativas erradas).
    Se o plano não tem fala nessa faixa (gancho marcado à mão num lugar sem corte), usa a faixa inteira,
    tirando o que o plano marcou como tentativa repetida e com folga no fim para não cortar a última sílaba.
    A folga nunca entra na frase seguinte (nem na anterior): relato de 19/12 (IMG 0007), o gancho do meio "...em
    qualquer formato de rosto." emendava "o meu rost-", começo da frase seguinte falada sem pausa."""
    s, e = max(0.0, x["s"] - FOLGA_INI), min(total, x["e"] + FOLGA_FIM)
    if frases:
        depois = [f["s"] for f in frases if f["s"] >= x["e"] - 0.05]
        antes = [f["e"] for f in frases if f["e"] <= x["s"] + 0.05]
        if depois:
            e = min(e, max(x["e"] + 0.02, min(depois) - 0.02))
        if antes:
            s = max(s, min(x["s"] - 0.02, max(antes) + 0.02))
    dentro = _dentro(trechos, s, e)
    if dentro:
        return dentro
    inteira = [{"s": round(s, 3), "e": round(e, 3), "texto": x.get("texto", ""), "zoom": 1.0}]
    return _subtrair(inteira, [(r["s"], r["e"]) for r in removidos or ()]) or inteira


# ---------------------------------------------------------------- GANCHOS DO MEIO (pedido de 08/12)
# Em vez de depender de gancho/meio/CTA gravados separados, o editor acha sozinho trechos FORTES do meio do vídeo
# (reação "uau", preço, benefício surpreendente, frase de impacto) e faz versões que ABREM com cada um deles; depois
# vem a apresentação do produto inteira (o trecho continua no lugar dele) e a CTA. Como nos vídeos da Natana que
# reaproveitam a mesma apresentação com aberturas diferentes. Opcional: opcoes.ganchos_do_meio = quantas versões.
MEIO_MIN_S, MEIO_MAX_S = 2.0, 9.0
_RE_FORTE = {
    "espanto": (2.0, re.compile(r"\b(uau|nossa|caraca|caramba|meu deus|não acredito|nao acredito|socorro|eita|vixe|"
                                r"que absurdo|surreal|impressionante|chocada|chocado|olha isso|olha só isso|olha que)\b")),
    "preço": (1.5, re.compile(r"\b(preço|preco|precinho|barato|barata|baratinho|metade do preço|desconto|"
                              r"r\$|reais|grátis|gratis|de graça|promoção|promocao|custa|paguei)\b")),
    "benefício": (1.0, re.compile(r"\b(melhor|perfeito|perfeita|incrível|incrivel|lindo|linda|maravilhos[oa]|amei|"
                                  r"apaixonad[oa]|demais|surpreendeu|resistente|dura|durou|não descasca|nao descasca|"
                                  r"parece muito mais caro|qualidade|vale (muito )?a pena)\b")),
    "curiosidade": (1.0, re.compile(r"\b(olha|repara|você sabia|voce sabia|segredo|ninguém|ninguem|nunca|"
                                    r"primeira vez|isso aqui|presta atenção|viu)\b")),
}
_COMECO_FRACO = re.compile(r"^(e|então|entao|aí|ai|porque|pois|mas|que|tipo|também|tambem|inclusive|depois|daí|dai)\b",
                           re.I)


def _nota_meio(texto, dur, surpresa=False):
    t = texto.lower()
    nota, motivos = 0.0, []
    for nome, (peso, rx) in _RE_FORTE.items():
        if rx.search(t):
            nota += peso; motivos.append(nome)
    if surpresa:
        nota += 1.5; motivos.append("voz/expressão de surpresa")
    if "!" in texto or "?" in texto:
        nota += 0.5
    if _COMECO_FRACO.match(t):
        nota -= 1.0                     # continua a frase anterior: abre pior sozinho
    if _tem_cta(texto):
        nota -= 2.0                     # chamada para comprar é CTA, não gancho
    if dur < 2.5 or dur > 8.0:
        nota -= 0.5
    if re.search(r"\b(" + "|".join(sorted(_PENDURA_HL, key=len, reverse=True)) + r")\W*$", t):
        nota -= 1.0                     # termina pendurada
    return nota, motivos


def _ganchos_do_meio(frases, hooks, ctas, duracao, n=3, surpresas=(), produto="", nota_min=1.5, ini=None, fim=None,
                     comuns=None):
    """Até n trechos fortes do CORPO (entre o último gancho e a 1ª CTA) para abrir versões alternativas.
    Cada candidato = 1 a 3 frases seguidas (2 a 9 s). IA (se houver chave) escolhe; senão, nota por palavras fortes
    (espanto, preço, benefício, curiosidade), reação de surpresa achada pelo áudio, e penalidade para começo
    "e/então/porque", CTA e final pendurado. Nada inventado: só fala real, com os tempos dela."""
    if n <= 0 or not frases:
        return []
    # só do CORPO: depois da zona de ganchos e antes da zona de CTAs (tentativa de gancho/CTA não vira gancho do meio)
    fins = [h["e"] for h in hooks if not h.get("meio")] + ([ini] if ini else [])
    ini = (max(fins) if fins else frases[0]["e"]) + 0.3
    fim = min([c["s"] for c in ctas] + [fim if fim is not None else duracao]) - 0.3
    comuns = _radicais_comuns(frases) if comuns is None else comuns
    corpo = [f for f in frases if f["s"] >= ini and f["e"] <= fim
             and not any(_mesma_ideia(f["texto"], h["texto"], comuns) for h in hooks + ctas if not h.get("meio"))]
    if len(corpo) < 3:
        return []
    cands = []
    for i in range(len(corpo)):
        for j in range(i, min(i + 3, len(corpo))):
            s, e = corpo[i]["s"], corpo[j]["e"]
            if e - s > MEIO_MAX_S:
                break
            if j > i and corpo[j]["s"] - corpo[j - 1]["e"] > 0.8:
                break                    # pausa longa no meio: já são falas separadas
            if e - s < MEIO_MIN_S:
                continue
            texto = " ".join(f["texto"] for f in corpo[i:j + 1])
            surp = any(m["s"] < corpo[i]["e"] and m["e"] > s for m in surpresas or ())
            # o gancho precisa COMEÇAR forte: nota da 1ª frase + metade do que as seguintes somam
            n1, mot = _nota_meio(corpo[i]["texto"], max(e - s, MEIO_MIN_S + 0.6), surp)
            resto = _nota_meio(" ".join(f["texto"] for f in corpo[i + 1:j + 1]), 3.0)[0] if j > i else 0.0
            nota = n1 + 0.5 * max(0.0, resto) - 0.3 * (j - i) - (0.5 if e - s < 2.5 or e - s > 8.0 else 0.0)
            cands.append({"s": s, "e": e, "texto": texto, "nota": round(nota, 2), "motivos": mot})
    escolhidos = None
    if os.environ.get("ANTHROPIC_API_KEY") and cands:
        escolhidos = _ganchos_do_meio_ia(corpo, n, produto)
    if escolhidos is None:
        escolhidos = []
        for c in sorted(cands, key=lambda c: (-c["nota"], c["e"] - c["s"])):
            if c["nota"] < nota_min:
                break
            if _RE_CTA_FORTE.search(c["texto"].lower()):
                continue                 # chamada para comprar nunca abre o vídeo
            if any(c["s"] < x["e"] + 0.3 and c["e"] > x["s"] - 0.3 for x in escolhidos):
                continue                 # longe dos já escolhidos (aberturas diferentes)
            escolhidos.append(c)
            if len(escolhidos) >= n:
                break
    # chamada para comprar nunca abre o vídeo, venha da IA ou da nota (relato 11/12); e o trecho precisa COMEÇAR uma
    # frase: se a fala anterior ficou pendurada ("...e agora a" + "minha última comprinha"), tirar o trecho do meio
    # deixaria a apresentação quebrada e abrir com ele soaria cortado
    def continua_anterior(c):
        ant = [f for f in frases if f["e"] <= c["s"] + 0.05]
        if not ant:
            return False
        f = ant[-1]
        return c["s"] - f["e"] < 1.5 and not re.search(r"[.?!…]$", f["texto"].strip())
    def pendurado(c):      # termina no meio da ideia ("...e agora a")
        t = c["texto"].strip()
        return not re.search(r"[.?!…]$", t) or t.rstrip(".…").split()[-1].lower() in _PENDURA_HL
    primeira = corpo[0]["s"] if corpo else None      # abrir com a 1ª fala do corpo = o vídeo normal, não é versão nova
    escolhidos = [c for c in escolhidos if not _RE_CTA_FORTE.search(c["texto"].lower()) and not continua_anterior(c)
                  and not pendurado(c) and abs(c["s"] - (primeira if primeira is not None else -99)) > 0.05]
    return [{"texto": c["texto"], "s": c["s"], "e": c["e"], "meio": True, "motivos": c.get("motivos", [])}
            for c in sorted(escolhidos, key=lambda c: c["s"])]


def _ganchos_do_meio_ia(corpo, n, produto=""):
    try:
        import anthropic
        linhas = "\n".join(f"{i}: [{f['s']:.1f}-{f['e']:.1f}] {f['texto']}" for i, f in enumerate(corpo))
        msg = anthropic.Anthropic().messages.create(
            model=os.environ.get("MODELO_IA", "claude-sonnet-5-5"), max_tokens=800,
            messages=[{"role": "user", "content":
                f"Este é o MEIO (apresentação do produto) de um vídeo de TikTok Shop. Produto: {produto or 'não informado'}.\n"
                "Uma frase por linha (índice: [início-fim] texto).\n\n" + linhas + "\n\n"
                f"Escolha até {n} trechos que funcionariam como GANCHO DE ABERTURA do vídeo (os 2 primeiros segundos "
                "que prendem a pessoa): reação de surpresa ('uau', 'nossa'), preço/oferta, benefício surpreendente, "
                "frase de impacto ou curiosidade. Cada trecho = 1 a 3 frases SEGUIDAS, de 2 a 9 segundos, que façam "
                "sentido sozinhas (começar no INÍCIO de uma frase, não começar com 'e/então/porque', não terminar no meio da ideia). Trechos "
                "diferentes entre si. Não escolha chamada para comprar (CTA). Se nada servir, lista vazia.\n"
                "Responda só JSON: {\"trechos\": [[i_ini, i_fim], ...]}"}])
        txt = _texto_ia(msg)
        d = json.loads(txt[txt.index("{"): txt.rindex("}") + 1])
        out = []
        for a, b in d.get("trechos", [])[:n]:
            a, b = int(a), int(b)
            if 0 <= a <= b < len(corpo) and corpo[b]["e"] - corpo[a]["s"] <= MEIO_MAX_S + 3:
                out.append({"s": corpo[a]["s"], "e": corpo[b]["e"], "motivos": ["escolhido pela IA"],
                            "texto": " ".join(f["texto"] for f in corpo[a:b + 1])})
        return out
    except Exception as e:
        print("ganchos do meio por IA falharam:", e)
        return None


def _so_o_corpo(corpo, hooks, ctas, duracao):
    """A gravação é [ganchos][corpo][CTAs]. O que sobrou ENTRE os ganchos (tentativa de gancho não marcada, comentário
    entre um take e outro) ou ENTRE as CTAs não é corpo: antes ia para o começo/fim de todas as versões.
    Só vale quando os ganchos estão no começo e as CTAs no fim (o jeito normal de gravar)."""
    hooks = [h for h in hooks if not h.get("meio")]
    if len(hooks) > 1 and min(h["s"] for h in hooks) < duracao * 0.35:
        fim_h = max(h["e"] for h in hooks) + FOLGA_FIM
        corpo = [t for t in corpo if t["s"] >= fim_h - 0.05]
    if len(ctas) > 1 and min(c["s"] for c in ctas) > duracao * 0.5:
        ini_c = min(c["s"] for c in ctas) - FOLGA_INI
        corpo = [t for t in corpo if t["e"] <= ini_c + 0.05]
    return corpo


# ---------------------------------------------------------------- ZONAS DA GRAVAÇÃO (relato de 11/12, vídeo IMG 0008)
# A gravação é sempre [zona de GANCHOS][CORPO][zona de CTAs]. Tudo o que foi gravado na zona de ganchos e não virou
# gancho (tentativa refeita, abertura repetida, pedaço solto) NUNCA entra no corpo; o mesmo vale para a zona de CTAs.
# Antes o corpo era "tudo menos os ganchos/CTAs marcados": a 3ª tentativa do gancho ("Tá tão barato que tem gente
# duvidando...") e a 1ª tentativa da CTA ("Então eu vou tentar deixar no carrinho laranja...") ficavam no meio de
# TODAS as versões (dois inícios de frase iguais e "carrinho laranja" logo depois do gancho).
# Regra de tentativas: quando a mesma ideia foi gravada mais de uma vez, fica a ÚLTIMA.
_RE_CTA_FORTE = re.compile(
    r"\b(carrinho|link|clica|clique|clicar|garante|garanta|garantir|aproveita|aproveite|aproveitar|corre lá|corre la|"
    r"vou deixar|vou tentar deixar|deixei|toca aqui|toque aqui|lá embaixo|la embaixo|aqui embaixo|bio)\b")


def _toks(texto):
    import unicodedata
    t = unicodedata.normalize("NFD", texto.lower())
    t = "".join(c for c in t if unicodedata.category(c) != "Mn")
    return re.findall(r"[a-z0-9]+", t)


def _radicais_comuns(frases):
    """Palavras que aparecem em quase todo o vídeo (nome do produto/marca: "Saint Germain", "óculos"): não servem para
    dizer que duas falas são a mesma ideia."""
    bl = _blocos(frases)
    if len(bl) < 5:
        return set()
    cont = {}
    for b in bl:
        for r in _rad(b["texto"]):
            cont[r] = cont.get(r, 0) + 1
    return {r for r, n in cont.items() if n >= 0.4 * len(bl)}


def _mesma_ideia(a, b, comuns=frozenset()):
    """a e b são a MESMA fala gravada de novo (tentativa refeita, mesmo reformulada)?
    - começam com as mesmas 3 palavras ("Tá tão barato que realmente..." / "Tá tão barato que tem gente..."); ou
    - quase todas as palavras com sentido da menor aparecem na maior (>= 3 em comum e >= 60%), sem contar o nome
      do produto, que aparece em tudo."""
    ta, tb = _toks(a), _toks(b)
    if len(ta) >= 4 and len(tb) >= 4 and ta[:3] == tb[:3]:
        return True
    ra, rb = _rad(a) - comuns, _rad(b) - comuns
    if not ra or not rb:
        return False
    c = len(ra & rb)
    return c >= 3 and c / min(len(ra), len(rb)) >= 0.6


def _pedaco_solto(texto):
    """Pedaço que não fica de pé sozinho ("Que você olhar aqui no carrinho laranja."): curto e começando no meio."""
    t = texto.strip().lower()
    return len(t.split()) <= 8 and (t.startswith(CONECTIVOS_INICIO) or t.split()[0] in ("que", "de", "do", "da", "no",
                                                                                        "na", "pra", "para", "com"))


def _zonas(frases, hooks, ctas, duracao, comuns=None):
    """Devolve (fim_ganchos, ini_ctas, extras_ganchos, extras_ctas).
    fim_ganchos: até onde vai a zona de ganchos (0 = não há). Ela se estende por cima de falas, logo depois dos
      ganchos, que REPETEM a ideia de um gancho (tentativa refeita) ou são pedaço solto.
    ini_ctas: onde começa a zona de CTAs (= duracao se não há). Ela se estende para trás por cima de falas com chamada
      forte (carrinho, link, garante...) ou que repetem uma CTA, e das falas curtas entre elas.
    extras_*: as falas dessas extensões (para o "fica a última tentativa")."""
    comuns = _radicais_comuns(frases) if comuns is None else comuns
    bl = _blocos(frases)
    hs = [h for h in hooks if not h.get("meio")]
    fim_g, extras_g = 0.0, []
    if hs and min(h["s"] for h in hs) < duracao * 0.35:
        fim_g = max(h["e"] for h in hs)
        ref = [h["texto"] for h in hs]
        while True:
            depois = [b for b in bl if b["s"] >= fim_g - 0.05]
            achou = None
            for k, b in enumerate(depois[:3]):          # olha até 3 falas adiante (outra abertura no meio)
                if b["s"] > duracao * 0.6 or b["e"] - b["s"] > MAX_GANCHO_S:
                    break
                if any(_mesma_ideia(b["texto"], r, comuns) for r in ref) or (k == 0 and _pedaco_solto(b["texto"])):
                    achou = depois[:k + 1]
                    break
            if not achou:
                break
            for b in achou:
                extras_g.append(b); ref.append(b["texto"])
            fim_g = achou[-1]["e"]
    ini_c, extras_c = duracao, []
    if ctas and min(c["s"] for c in ctas) > duracao * 0.5:
        ini_c = min(c["s"] for c in ctas)
        ref = [c["texto"] for c in ctas]
        antes = [b for b in bl if b["e"] <= ini_c + 0.05 and b["s"] >= fim_g - 0.05]
        pend, pendentes = 0.0, []
        for b in reversed(antes):
            if b["s"] < duracao * 0.5:
                break
            if _RE_CTA_FORTE.search(b["texto"].lower()) or any(_mesma_ideia(b["texto"], r, comuns) for r in ref):
                extras_c[:0] = [b] + pendentes
                ini_c, pend, pendentes = b["s"], 0.0, []
                continue
            pend += b["e"] - b["s"]; pendentes.insert(0, b)
            if pend > 8.0:
                break
    return fim_g, ini_c, extras_g, extras_c


def _ultima_tentativa(lista, extras, comuns):
    """Cada gancho/CTA escolhido que foi regravado DEPOIS (fala extra da mesma zona com a mesma ideia) é trocado pela
    última gravação. Extras que não repetem nenhum escolhido não viram alternativa nova (ficam fora do vídeo)."""
    out = []
    for x in lista:
        y = dict(x)
        for b in extras:
            if b["s"] > y["s"] and _mesma_ideia(b["texto"], y["texto"], comuns) and b["e"] - b["s"] <= MAX_GANCHO_S:
                y.update(s=b["s"], e=b["e"], texto=b["texto"])
        out.append(y)
    # duas escolhas que viraram a mesma gravação: fica uma
    vistos, final = set(), []
    for y in sorted(out, key=lambda z: z["s"]):
        if (round(y["s"], 2), round(y["e"], 2)) not in vistos:
            vistos.add((round(y["s"], 2), round(y["e"], 2))); final.append(y)
    return final


def _recomecos(lista):
    """Duas escolhas que COMEÇAM com as mesmas 3 palavras são a mesma frase gravada de novo ("Tá tão barato que
    realmente..." / "Tá tão barato que tem gente..."): fica a última. Alternativas de verdade começam diferente."""
    out = []
    for i, x in enumerate(lista):
        tx = _toks(x["texto"])
        depois = [y for y in lista[i + 1:] if y["s"] > x["s"]]
        if len(tx) >= 4 and any(len(_toks(y["texto"])) >= 4 and _toks(y["texto"])[:3] == tx[:3] for y in depois):
            continue
        out.append(x)
    return out


def _normalizar(frases, hooks, ctas, duracao):
    """Ganchos/CTAs achados sozinhos (IA ou pausas): aplica "fica a última tentativa" com as zonas."""
    comuns = _radicais_comuns(frases)
    _fg, _ic, eg, ec = _zonas(frases, hooks, ctas, duracao, comuns)
    meio = [h for h in hooks if h.get("meio")]
    hs = [h for h in hooks if not h.get("meio")]
    hs = _recomecos(sorted(_ultima_tentativa(hs, eg, comuns) if eg else hs, key=lambda x: x["s"]))
    cs = _recomecos(sorted(_ultima_tentativa(ctas, ec, comuns) if ec else ctas, key=lambda x: x["s"]))
    return hs + meio, cs


def _conferir_versao(tr, h, c, comuns, frases=None):
    """Última barreira de cada versão: o corpo não pode repetir a ideia do gancho (gancho normal) nem da CTA dela
    ("dois inícios de frase iguais"). Gancho do MEIO repete de propósito: ele abre e volta no lugar dele."""
    if not tr:
        return tr
    out = []
    for t in tr:
        txt = t.get("texto") or ""
        if frases is not None:
            # o texto de um pedaço recortado é herdado do trecho inteiro: usa só as frases que estão DENTRO dele
            txt = " ".join(f["texto"] for f in frases if f["s"] >= t["s"] - 0.1 and f["e"] <= t["e"] + 0.2)
        parecida = lambda ref: (len(_rad(txt) - comuns) <= 1.5 * max(1, len(_rad(ref) - comuns))
                                and _mesma_ideia(txt, ref, comuns))   # trecho longo do corpo não é "repetição"
        if t.get("_parte") == "corpo" and len(txt.split()) >= 4 and (
                (h and not h.get("meio") and parecida(h["texto"])) or (c and parecida(c["texto"]))):
            continue
        out.append(t)
    return out

def _resolver(frases, lista):
    out = []
    for t in lista or []:
        if not (t.get("texto") or "").strip():
            continue
        faixa = (t["s"], t["e"]) if t.get("s") is not None and t.get("e") is not None else _casar_texto(frases, t["texto"])
        if faixa:
            s, e = float(faixa[0]), float(faixa[1])
            # gancho/CTA que termina (ou começa) no MEIO de uma frase da fala é estendido até a frase inteira: nunca
            # deixar "...acabou de entrar num preço" cortado e o resto da frase solto no corpo (relato 11/12)
            for f in frases:
                if f["s"] + 0.2 < e < f["e"] - 0.2 and f["e"] - s <= MAX_GANCHO_S + 5:
                    e = f["e"]
                if f["s"] + 0.2 < s < f["e"] - 0.2 and e - f["s"] <= MAX_GANCHO_S + 5:
                    s = f["s"]
            out.append({"texto": t["texto"].strip(), "s": s, "e": e, **({"meio": True} if t.get("meio") else {})})
    return out


def _fechamento_com_a_fala_antes(ctas, extras, pausa=2.5):
    """CTA que é só um fechamento curto ("Já garante o seu antes que a sua cor favorita esgote.", 2,5 s) colado na fala
    de antes ("Essa cor aqui que eu escolhi... vou deixar no carrinho laranja... Tem várias amigas relatando...") é
    UMA chamada só. Antes a zona de CTAs tratava a fala de antes como tentativa velha da CTA e ela sumia de TODAS as
    versões (IMG 0012, ensaio de 23/12: fala boa de 12 s cortada)."""
    out = []
    for c in sorted(ctas, key=lambda x: x["s"]):
        c = dict(c)
        if c["e"] - c["s"] <= 4.5:
            antes = sorted([b for b in extras if b["e"] <= c["s"] + 0.05 and not any(
                o is not c and o["s"] - 0.05 <= b["s"] and b["e"] <= o["e"] + 0.05 for o in ctas)], key=lambda b: b["s"])
            while antes and c["s"] - antes[-1]["e"] < pausa:
                b = antes.pop()
                c.update(s=b["s"], texto=(b["texto"] + " " + c["texto"]).strip())
        out.append(c)
    return out


def _combinacoes_unico(plano, frases, comb, duracao, deteccao=None, meio=0, surpresas=(), produto="", alvo=None):
    """Opção "tem mais ganchos e CTAs / identificar sozinho" DESMARCADA (e nada marcado à mão): a pessoa diz que o
    vídeo tem 1 gancho e 1 CTA, então sai O VÍDEO DELA, na ordem em que ela falou. Só saem as tentativas REPETIDAS
    de verdade: um gancho/CTA (ou fala da zona deles) que ela fala de novo depois com a mesma ideia ou começando
    igual (fica a última, como no resto do editor). Relatos da Natana 19 e 23/12: com a opção desmarcada as 3 CTAs
    do IMG 0008 ("Então eu vou tentar deixar...", "A Saint Germain não trabalha...", "Como eu sei que...") ficavam
    todas; e o ensaio de 23/12 mostrou que "ficar só com o último gancho/CTA" apagava fala boa (IMG 0007 perdia
    "Falso e falso. Muito cuidado..."; IMG 0012 perdia "Essa cor aqui que eu escolhi... Tem várias amigas...").
    Ganchos do meio (meio > 0) continuam: cada um abre uma versão e sai do lugar dele."""
    comb = comb or {}
    comuns = _radicais_comuns(frases)
    varias = False
    if comb.get("unico") and comb.get("tirar") is not None:      # refazendo uma versão: o mesmo corte de antes
        tirar = [(a, b) for a, b in comb["tirar"]]
        abertura = comb.get("abertura")
        varias = True                                            # o corte já foi conferido na 1ª vez
        hooks = [h for h in _resolver(frases, comb.get("hooks")) if not h.get("meio")]
        ctas = _resolver(frases, comb.get("ctas"))
    else:
        if (deteccao or {}).get("status") == "pronta":
            hooks, ctas = _resolver(frases, deteccao.get("hooks")), _resolver(frases, deteccao.get("ctas"))
        else:
            hooks, ctas, _ = _detectar_hooks_ctas(frases, duracao)
        hooks = [h for h in hooks if not h.get("meio")]
        fim_g, ini_c, _eg, _ec = _zonas(frases, hooks, ctas, duracao, comuns)
        bl = _blocos(frases)
        zona_g = hooks + [b for b in bl if fim_g and b["e"] <= fim_g + 0.05]
        zona_c = ctas + [b for b in bl if ctas and b["s"] >= ini_c - 0.05]

        def silencio_antes(t):
            antes = [f["e"] for f in frases if f["e"] <= t + 0.05]
            return max(t - FOLGA_INI, (max(antes) + 0.03) if antes else 0.0)

        def _g4(t):
            tk = _toks(t)
            return {tuple(tk[i:i + 4]) for i in range(len(tk) - 3)}
        g4_corpo = set()
        for f in frases:
            if not any(z["s"] - 0.05 <= f["s"] and f["e"] <= z["e"] + 0.05 for z in zona_g + zona_c):
                g4_corpo |= _g4(f["texto"])

        def tentativas(zona, min_g4):
            """Fala da zona que ela grava de novo depois (mesma ideia ou começando igual): sai do começo dela até o
            começo da regravação, com o que estiver no meio (a tentativa velha inteira, como na regra 1j)."""
            xs = sorted({(round(x["s"], 2), round(x["e"], 2)): x for x in zona}.values(), key=lambda x: x["s"])
            out = []
            for k, x in enumerate(xs):
                tx = _toks(x["texto"])
                for y in xs[k + 1:]:
                    if y["s"] < x["e"] - 0.05:
                        continue
                    ty = _toks(y["texto"])
                    # mesma ideia, começa igual, ou repete um pedaço de 4 palavras que o corpo não tem ("que loucura é
                    # essa", "que bom que eles conseguiram"): é a mesma fala gravada de novo
                    if (_mesma_ideia(x["texto"], y["texto"], comuns) or (len(tx) >= 4 and len(ty) >= 4 and tx[:3] == ty[:3])
                            or len((_g4(x["texto"]) & _g4(y["texto"])) - g4_corpo) >= min_g4):
                        out.append((round(silencio_antes(x["s"]), 3), round(silencio_antes(y["s"]), 3)))
                        break
            return out
        # na chamada, frase como "a sua cor favorita" volta de propósito ("escolher a sua cor favorita... antes que a sua
        # cor favorita esgote"): lá só conta repetição de 5+ palavras seguidas
        tirar = tentativas(zona_g, 1) + tentativas(zona_c, 2)
        # 4+ aberturas (ou 4+ chamadas) diferentes gravadas em sequência é gravação de VÁRIAS versões (IMG 4954: 7
        # aberturas e 5 chamadas, o vídeo saía com 132 s). Com a opção desmarcada sai um vídeo só: fica a última de
        # cada. Com até 3 (IMG 0007: "Falso e falso..." + "Eu tenho várias coisas..." + "Tá tão barato...") é uma
        # abertura falada em partes e fica inteira.
        varias = len(hooks) >= 4 or len(ctas) >= 4
        if len(hooks) >= 4:
            hs = sorted(hooks, key=lambda x: x["s"])
            tirar.append((round(silencio_antes(hs[0]["s"]), 3), round(silencio_antes(hs[-1]["s"]), 3)))
        if len(ctas) >= 4:
            cs = sorted(ctas, key=lambda x: x["s"])
            tirar.append((round(silencio_antes(min(cs[0]["s"], ini_c or cs[0]["s"])), 3), round(silencio_antes(cs[-1]["s"]), 3)))
        dentro = lambda x: any(a - 0.05 <= x["s"] and x["e"] <= b + 0.05 for a, b in tirar)
        # onde acaba a abertura dela (todas as partes): a versão com gancho do meio abre com ele no lugar disso
        prox = [f["s"] for f in frases if fim_g and f["s"] >= fim_g - 0.05]
        abertura = round(silencio_antes(min(prox)), 3) if hooks and prox else None
        hooks = [h for h in hooks if not dentro(h)][:1]
        ctas = [c for c in ctas if not dentro(c)][-1:]
    video = _subtrair(plano["trechos"], tirar)
    dur = lambda xs: sum(t["e"] - t["s"] for t in xs)
    # trava: nunca apaga mais da metade da fala (gravação de várias versões: até 70%, é o que as outras versões levam)
    if dur(video) < (0.3 if varias else 0.5) * dur(plano["trechos"]):
        video, tirar = [dict(t) for t in plano["trechos"]], []
    for t in video:
        t["_parte"] = "corpo"
    meios = [h for h in _resolver(frases, comb.get("hooks")) if h.get("meio")] if comb.get("unico") else []
    if meio and not meios:
        ini = hooks[0]["e"] if hooks else None
        fim = ctas[0]["s"] if ctas else None
        meios = _ganchos_do_meio(frases, hooks, ctas, duracao, meio, surpresas, produto, ini=ini, fim=fim, comuns=comuns)
        meios = [m for m in meios if not any(a - 0.05 <= m["s"] and m["e"] <= b + 0.05 for a, b in tirar)]
    todos = hooks + [dict(m, meio=True) for m in meios]
    if todos:
        todos[0] = dict(todos[0], tirar=[list(x) for x in tirar], abertura=abertura)   # vai junto nas filhas (refazer igual)
    rem = plano.get("removidos") or []
    saida = [("Gancho 1" if meios else None, 0 if hooks else None, 0 if ctas else None, _limpos(video))]
    for k, m in enumerate(meios):
        i = len(hooks) + k
        # gancho do meio ABRE a versão no lugar da abertura (igual à opção marcada): sem "Falso e falso..." depois dele
        resto = _subtrair(video, [(0.0, abertura)]) if abertura and abertura < m["s"] else video
        tr = _faixa(plano["trechos"], m, duracao, rem, frases) + _sem_o_gancho_do_meio(resto, m, frases)
        saida.append((f"Gancho do meio {k + 1}", i, 0 if ctas else None, _limpos(tr)))
    if alvo is not None:
        hi = alvo[0]
        saida = [x for x in saida if x[1] == hi][:1] or saida[:1]
    return saida, todos, ctas


def _combinacoes(plano, frases, comb, duracao, deteccao=None, meio=0, surpresas=(), produto="", alvo=None):
    """Devolve ([(rotulo, hook_idx, cta_idx, trechos)], hooks, ctas). Sem ganchos/CTAs múltiplos, só o vídeo normal.
    meio = quantas versões a mais abrindo com trechos fortes do meio (ganchos do meio); 0 = desligado.
    Ordem de cada versão: GANCHO (abre) + CORPO + CTA (fecha). O corpo é só o que está entre a zona de ganchos e a
    zona de CTAs (_zonas): tentativa de gancho/CTA nunca fica no meio do vídeo."""
    comb = comb or {}
    # opção "tem mais ganchos e CTAs / identificar sozinho" DESMARCADA e nada marcado à mão: a pessoa diz que o vídeo
    # tem 1 gancho e 1 CTA. Mas ela pode ter gravado o gancho ou a CTA mais de uma vez (relato da Natana 23/12: "às
    # vezes dá uns bugs e eu edito no TikTok"; no IMG 0008 as 3 tentativas do gancho e as 3 da CTA ficavam TODAS no
    # vídeo, uma atrás da outra). Então acha as tentativas do mesmo jeito e fica a ÚLTIMA de cada: 1 vídeo só.
    if comb.get("unico") or (not comb.get("automatico", True) and not (comb.get("hooks") or comb.get("ctas"))):
        return _combinacoes_unico(plano, frases, comb, duracao, deteccao, meio, surpresas, produto, alvo)
    if comb.get("automatico", True):
        if (deteccao or {}).get("status") == "pronta":
            hooks, ctas = _resolver(frases, deteccao.get("hooks")), _resolver(frases, deteccao.get("ctas"))
        else:
            hooks, ctas, _ = _detectar_hooks_ctas(frases, duracao)
        hooks, ctas = _normalizar(frases, hooks, ctas, duracao)
    else:
        hooks, ctas = _resolver(frases, comb.get("hooks")), _resolver(frases, comb.get("ctas"))
    comuns = _radicais_comuns(frases)
    fim_g, ini_c, _eg, _ec = _zonas(frases, hooks, ctas, duracao, comuns)
    ctas2 = _fechamento_com_a_fala_antes(ctas, _ec)
    if ctas2 != ctas:
        ctas = ctas2
        fim_g, ini_c, _eg, _ec = _zonas(frases, hooks, ctas, duracao, comuns)
    if meio and not any(h.get("meio") for h in hooks):
        if not hooks:            # nenhum gancho marcado: o começo do vídeo é o gancho original
            hooks = [dict(x) for x in _detectar_hooks_ctas(frases, duracao)[0][:1]]
            fim_g, ini_c, _eg, _ec = _zonas(frases, hooks, ctas, duracao, comuns)
        hooks = hooks + _ganchos_do_meio(frases, hooks, ctas, duracao, meio, surpresas, produto,
                                         ini=fim_g or None, fim=ini_c if ctas else None, comuns=comuns)
    # gancho do meio: abre o vídeo e SAI do lugar dele na apresentação (11/12: a mesma frase falada 2x no vídeo era
    # justamente a reclamação; antes, de 08/12, ele ficava também no meio)
    faixas = [(x["s"] - FOLGA_INI, x["e"] + FOLGA_FIM) for x in hooks + ctas if not x.get("meio")]
    if fim_g:
        faixas.append((0.0, fim_g + FOLGA_FIM))
    if ctas and ini_c < duracao:
        faixas.append((ini_c - FOLGA_INI, duracao + 1))
    corpo = _subtrair(plano["trechos"], faixas)
    corpo = _so_o_corpo(corpo, hooks, ctas, duracao)
    for t in corpo:
        t["_parte"] = "corpo"
    if len(hooks) <= 1 and len(ctas) <= 1:
        # um gancho e uma CTA: o vídeo normal. Só remonta se as zonas tiraram alguma tentativa do meio.
        h, c = (hooks[0] if hooks else None), (ctas[0] if ctas else None)
        rem = plano.get("removidos") or []
        tr = (_faixa(plano["trechos"], h, duracao, rem, frases) if h else []) + corpo + (_faixa(plano["trechos"], c, duracao, rem, frases) if c else [])
        tr = _conferir_versao(tr, h, c, comuns, frases)
        dur = lambda xs: sum(t["e"] - t["s"] for t in xs)
        # trava contra ganchos/CTAs mal achados que apagariam a apresentação: o vídeo não pode cair para menos da metade
        minimo = 0.5
        if not hooks and not ctas or dur(tr) >= dur(plano["trechos"]) - 0.3 or dur(tr) < minimo * dur(plano["trechos"]):
            return [(None, None, None, plano["trechos"])], hooks, ctas
        return [(None, None, None, _limpos(tr))], hooks, ctas
    todos_h = list(enumerate(hooks))
    hs = [x for x in todos_h if not x[1].get("meio")] or [(None, None)]
    ms = [x for x in todos_h if x[1].get("meio")]
    cs = list(enumerate(ctas)) or [(None, None)]
    if alvo is not None:
        # refazendo UMA versão (recusada na Aprovação): exatamente o gancho e a CTA dela, seja qual for a regra
        hi, ci = alvo
        h_a = next((x for x in todos_h if x[0] == hi), (None, None))
        c_a = next((x for x in cs if x[0] == ci), cs[0])
        pares = [(h_a, c_a)]
    elif _modo_combinacoes(comb, len(hs), len(cs)) == "pares":
        # cada gancho e cada CTA aparecem pelo menos uma vez: 9 ganchos x 9 CTAs = 9 vídeos (G1+C1, G2+C2...)
        n = max(len(hs), len(cs))
        pares = [(hs[k % len(hs)], cs[k % len(cs)]) for k in range(n)]
    else:   # todas as combinações: 9 x 9 = 81 vídeos
        pares = [(a, b) for a in hs for b in cs]
    if alvo is None:
        # ganchos do meio: UMA versão por gancho do meio, revezando a CTA (relato da Natana 19/12, IMG 0008: "gerou
        # vídeos repetidos"; antes cada gancho do meio ia com TODAS as CTAs e "Gancho do meio 1 + CTA 1/2/3" e
        # "Gancho do meio 2 + CTA 1/2/3" eram a mesma apresentação inteira com só a abertura ou o fim trocado)
        pares += [(m, cs[k % len(cs)]) for k, m in enumerate(ms)]
    saida = []
    for (i, h), (j, c) in pares:
        rem = plano.get("removidos") or []
        corpo_v = _sem_o_gancho_do_meio(corpo, h, frases) if h and h.get("meio") else corpo
        tr = (_faixa(plano["trechos"], h, duracao, rem, frases) if h else []) + corpo_v + (_faixa(plano["trechos"], c, duracao, rem, frases) if c else [])
        tr = _limpos(_conferir_versao(tr, h, c, comuns, frases))
        nome_h = ""
        if h and h.get("meio"):
            nome_h = f"Gancho do meio {sum(1 for x in hooks[:i + 1] if x.get('meio'))}"
        elif h and len(hooks) > 1:
            nome_h = f"Gancho {sum(1 for x in hooks[:i + 1] if not x.get('meio'))}"
        rot = " + ".join(x for x in (nome_h, f"CTA {j + 1}" if c and len(ctas) > 1 else "") if x)
        if any(_quase_igual(tr, o[3]) for o in saida):
            print("versão igual a outra, não sai:", rot)
            continue                       # nunca duas versões iguais (ou quase) na Aprovação
        saida.append((rot, i, j, tr))
    return saida, hooks, ctas


def _quase_igual(a, b, tol=1.5):
    """Duas versões com (quase) os mesmos trechos do bruto, na mesma ordem: diferença menor que tol segundos."""
    def tempo(xs):
        return sum(t["e"] - t["s"] for t in xs)
    if abs(tempo(a) - tempo(b)) > tol:
        return False
    # o que uma tem e a outra não (por tempo do bruto)
    def sobra(xs, ys):
        tot = 0.0
        for t in xs:
            cob = sum(max(0.0, min(t["e"], u["e"]) - max(t["s"], u["s"])) for u in ys)
            tot += max(0.0, (t["e"] - t["s"]) - cob)
        return tot
    if sobra(a, b) + sobra(b, a) > tol:
        return False
    # mesma abertura: os primeiros segundos vêm do mesmo lugar do bruto
    return abs(a[0]["s"] - b[0]["s"]) < 0.5 if a and b else True


# ---------------------------------------------------------------- PEDIR AJUSTE (relato da Natana, 19/12)
# Na Aprovação a pessoa escreve o que está errado ("aos 58 segundos inicia o CTA 'se tiver aparecendo', e depois eu
# repito... Cortar esse primeiro") e o vídeo volta para a edição. Antes o editor refazia IGUAL, sem ler o pedido.
# Agora: o tempo citado é o do vídeo que ela viu (com a capa de 0,1 s e a 1.1x), então cada palavra mantida ganha o
# seu tempo no vídeo final; a IA (ou, sem ela, as aspas + o tempo citado) diz quais palavras saem.
CAPA_S = 0.1
_RE_TEMPO = re.compile(r"(?:(\d{1,2}):(\d{2}))|(\d{1,3})(?:[.,](\d))?\s*(?:s\b|seg|segundo)", re.I)
_RE_ASPAS = re.compile(r"[\"“”«»]([^\"“”«»]{2,}?)[\"“”«»]")


def _palavras_no_final(trechos, palavras, vel):
    """Palavras que ficaram no vídeo, com o tempo de cada uma NO VÍDEO FINAL (capa + trechos em 1.1x)."""
    out, acc = [], CAPA_S
    for t in trechos:
        for w in palavras:
            m = (w["s"] + w["e"]) / 2
            if t["s"] <= m < t["e"] and _sem_acento(w["w"]).strip():
                out.append(dict(w, t=round(acc + (max(w["s"], t["s"]) - t["s"]) / vel, 2)))
        acc += (t["e"] - t["s"]) / vel
    return out


def _ajuste_ia(fala, pedido):
    """Índices [i, j] das palavras que o pedido manda tirar, pela IA. None se a IA não respondeu."""
    try:
        import anthropic
        linhas = " ".join(f"{i}:{w['w']}" + (f"[{w['t']:.0f}s]" if i % 8 == 0 else "") for i, w in enumerate(fala))
        msg = anthropic.Anthropic().messages.create(
            model=os.environ.get("MODELO_IA", "claude-sonnet-5-5"), max_tokens=600,
            messages=[{"role": "user", "content":
                "Fala de um vídeo de TikTok já editado, palavra por palavra no formato índice:palavra, com o tempo do vídeo "
                "em segundos [Ns] a cada 8 palavras:\n\n" + linhas + "\n\nA criadora pediu este ajuste:\n\"" + pedido +
                "\"\n\nQuais palavras devem SAIR do vídeo para cumprir o pedido? Em repetição, sai a 1ª tentativa e fica "
                "a última. Tire frases inteiras (do começo da tentativa até antes do recomeço), nunca metade de palavra. "
                "Se o trecho citado não estiver mais onde o pedido diz (já foi corrigido), não corte nada: nunca tire "
                "fala boa de outro lugar. Se o pedido não for de cortar fala ou não der para saber, lista vazia.\n"
                "Responda só JSON: {\"cortar\": [[i_ini, i_fim], ...]}"}])
        txt = _texto_ia(msg)
        d = json.loads(txt[txt.index("{"): txt.rindex("}") + 1])
        return [(int(a), int(b)) for a, b in d.get("cortar", [])]
    except Exception as e:
        print("ajuste pela IA falhou:", e)
        return None


def _ajuste_heuristica(fala, pedido):
    """Sem IA: o trecho entre aspas, perto do tempo citado. "repet..." -> sai do trecho até o recomeço (mesmas
    2 primeiras palavras mais adiante); senão sai a frase que tem o trecho."""
    aspas = _RE_ASPAS.findall(pedido)
    if not aspas:
        return []
    m = _RE_TEMPO.search(pedido)
    t_ref = None
    if m:
        t_ref = int(m.group(1)) * 60 + int(m.group(2)) if m.group(1) else int(m.group(3)) + int(m.group(4) or 0) / 10
    toks = [_sem_acento(w["w"]).strip() for w in fala]
    out = []
    for a in aspas:
        alvo = [x for x in _sem_acento(a).split() if x]
        if not alvo:
            continue
        n = min(len(alvo), 4)
        achados = [i for i in range(len(toks) - n + 1)
                   if sum(toks[i + k] == alvo[k] for k in range(n)) >= max(1, n - 1) and toks[i] == alvo[0]]
        if not achados:
            continue
        if re.search(r"gancho|in[ií]cio|come[cç]o", pedido, re.I) and t_ref is None:
            achados = [i for i in achados if fala[i]["t"] <= 12.0]   # falou do gancho: só o começo do vídeo
            if not achados:
                continue        # o trecho citado não está mais no gancho (já foi corrigido): não corta fala boa
        repete = bool(re.search(r"repet|repit|de novo|novamente|duas vezes|2x", pedido, re.I))
        if repete:   # a 1ª vez é a que tem outra vez DEPOIS (o tempo que a pessoa cita pode estar uns segundos fora)
            com_depois = [i for i in achados if any(j > i and fala[j]["t"] - fala[i]["t"] <= 25 for j in achados)]
            achados = com_depois or achados
        i = min(achados, key=lambda i: abs(fala[i]["t"] - t_ref) if t_ref is not None else i)
        if repete:
            prox = [j for j in range(i + 1, len(toks) - 1)
                    if toks[j] == toks[i] and (len(alvo) < 2 or toks[j + 1] == toks[i + 1]) and fala[j]["t"] - fala[i]["t"] <= 25]
            if prox:
                out.append((i, prox[0] - 1)); continue
        # a frase inteira em volta do trecho: volta até o fim da frase anterior e vai até o fim desta
        a0 = i
        while a0 > 0 and not re.search(r"[.?!…]$", fala[a0 - 1]["w"]) and fala[a0]["s"] - fala[a0 - 1]["e"] < 0.45:
            a0 -= 1
        b0 = i
        while b0 < len(fala) - 1 and not re.search(r"[.?!…]$", fala[b0]["w"]) and fala[b0 + 1]["s"] - fala[b0]["e"] < 0.45:
            b0 += 1
        out.append((a0, b0))
    return out


def _aplicar_ajustes(trechos, palavras, pedidos, vel):
    """Devolve (trechos sem o que os pedidos mandaram tirar, [o que saiu]). Um pedido por vez, em ordem: cada um
    foi escrito vendo a versão que já tinha os pedidos anteriores, então o tempo citado é o dessa versão."""
    feito_total = []
    dur0 = sum(t["e"] - t["s"] for t in trechos)
    for pedido in pedidos:
        if not _RE_ASPAS.search(pedido) and not _RE_TEMPO.search(pedido) and len(pedido.split()) < 4:
            continue                                  # "Ajustes solicitados": nada para fazer
        fala = _palavras_no_final(trechos, palavras, vel)
        if not fala:
            break
        faixas = _ajuste_ia(fala, pedido)
        if faixas is None:
            faixas = _ajuste_heuristica(fala, pedido)
        cortes, feito = [], []
        for a, b in faixas:
            if not (0 <= a <= b < len(fala)) or b - a > 60:
                continue                              # pedido mal entendido: nunca apaga meio vídeo
            ini = fala[a]["s"] - 0.03
            if a > 0:
                ini = max(ini, fala[a - 1]["e"] + 0.02)   # nunca come o fim da palavra anterior
            fim = fala[b + 1]["s"] - 0.03 if b + 1 < len(fala) else fala[b]["e"] + 0.3
            cortes.append((ini, max(ini, fim)))
            feito.append({"pedido": pedido[:200], "texto": " ".join(w["w"] for w in fala[a:b + 1]),
                          "no_video": [fala[a]["t"], fala[b]["t"]]})
        novos = _subtrair(trechos, cortes) if cortes else trechos
        if sum(t["e"] - t["s"] for t in novos) < 0.6 * dur0:
            print("ajuste pediria cortar demais; ignorado:", feito)
            continue
        trechos, feito_total = novos, feito_total + feito
    return trechos, feito_total


def _sem_o_gancho_do_meio(corpo, h, frases):
    """Tira do corpo o trecho que já abriu o vídeo (gancho do meio), cortando no silêncio entre as falas vizinhas
    (nunca no fim/início de palavra)."""
    antes = [f["e"] for f in frases if f["e"] <= h["s"] + 0.05]
    depois = [f["s"] for f in frases if f["s"] >= h["e"] - 0.05]
    a = max(h["s"] - FOLGA_INI, (max(antes) + 0.03) if antes else 0.0)
    b = min(h["e"] + FOLGA_FIM, (min(depois) - 0.03) if depois else h["e"] + FOLGA_FIM)
    out = _subtrair(corpo, [(a, max(a, b))])
    for t in out:
        t["_parte"] = "corpo"
    return out


def _limpos(tr):
    return [{k: v for k, v in t.items() if k != "_parte"} for t in tr]


MAX_TODAS = int(os.environ.get("MAX_TODAS", "12"))   # até aqui, "automático" gera todas as combinações; acima, uma por gancho/CTA


def _modo_combinacoes(comb, n_hooks, n_ctas):
    """"todas" = cada gancho com cada CTA; "pares" = cada um aparece pelo menos uma vez.
    A pessoa escolhe no envio; sem escolha, todas até MAX_TODAS vídeos e pares acima disso."""
    modo = (comb or {}).get("modo")
    if modo in ("todas", "pares"):
        return modo
    return "todas" if n_hooks * n_ctas <= MAX_TODAS else "pares"


def _versoes_em_paralelo(db, v, combos, hooks, ctas, produto_id):
    """Cria um vídeo filho para cada combinação extra (Gancho i + CTA j) e manda editar cada um na sua máquina.
    Os filhos recebem os ganchos/CTAs JÁ marcados (com tempos), para escolherem exatamente a mesma combinação.
    Devolve só a 1ª combinação (fica neste vídeo) ou None se não deu para criar os filhos (aí edita em sequência)."""
    modo = _modo_combinacoes(v.get("combinacoes") or (v.get("opcoes") or {}).get("combinacoes"),
                             max(1, len(hooks)), max(1, len(ctas)))
    tirar = next((x.get("tirar") for x in hooks if x.get("tirar") is not None), None)
    abertura = next((x.get("abertura") for x in hooks if x.get("tirar") is not None), None)
    fixas = {"automatico": False, "modo": modo, **({"unico": True, "tirar": tirar, "abertura": abertura} if tirar is not None else {}),
             "hooks": [{"id": f"h{i + 1}", "texto": x["texto"], "s": x["s"], "e": x["e"], **({"meio": True} if x.get("meio") else {})}
                       for i, x in enumerate(hooks)],
             "ctas": [{"id": f"c{i + 1}", "texto": x["texto"], "s": x["s"], "e": x["e"]} for i, x in enumerate(ctas)]}
    criados = []
    try:
        _status(db, v["id"], combinacoes=fixas)
        for rotulo, hi, ci, _tr in combos[1:]:
            novo = {kk: v.get(kk) for kk in ("owner_id", "titulo", "produto", "headline", "opcoes", "bruto_path", "estilo_id")}
            novo.update(titulo=f"{v['titulo']} · {rotulo}", origem_id=v["id"], produto_id=produto_id, combinacoes=fixas,
                        hook_idx=hi, cta_idx=ci, variante=rotulo, status="editando", etapa=0, progresso=0, versao=1)
            criados.append(db.table("videos").insert(novo).execute().data[0]["id"])
        for cid in criados:
            try:
                editar.spawn(cid)
            except Exception as e:   # o vigia pega da fila no próximo minuto
                print("versão não iniciada agora:", cid, e)
                _status(db, cid, status="fila")
        return combos[:1]
    except Exception as e:
        print("versões em paralelo falharam:", e)
        return combos[:1] if criados else None   # alguma já foi criada: não duplica editando em sequência


def _dicas_transcricao(db, v):
    """Nomes que o Whisper precisa escrever certo: produto do vídeo (nome + palavras) e produtos da conta."""
    dicas = []
    try:
        for p in db.table("produtos").select("nome, palavras").eq("owner_id", v["owner_id"]).limit(30).execute().data or []:
            dicas += [p.get("nome") or ""] + list(p.get("palavras") or [])
    except Exception as e:
        print("produtos indisponíveis para a transcrição:", e)
    vistos, out = set(), []
    for d in dicas:
        d = " ".join(str(d).split())
        if 3 <= len(d) <= 40 and d.lower() not in vistos:
            vistos.add(d.lower()); out.append(d)
    return out[:40]


def _transcrever(db, v, bruto, editor, completa=False):
    """Transcreve uma vez só: guarda brutos/<dono>/<id>/transcricao-v4.json e reaproveita (prévia de ganchos e edição).
    Devolve as frases LIMPAS (sem as tentativas erradas), as mesmas que o plano de cortes usa.
    completa=True devolve (frases_limpas, palavras_mantidas, transcricao_inteira)."""
    tr_path = editor.paths(bruto)[0]
    cache = str(pathlib.PurePosixPath(v["bruto_path"].removeprefix("r2:")).parent / "transcricao-v4.json")   # fica no Supabase (pequeno). v4 = com a 2ª escuta (18/12)
    try:
        with open(tr_path, "wb") as f:
            f.write(db.storage.from_("brutos").download(cache))
    except Exception:
        editor.transcribe(bruto, dicas=_dicas_transcricao(db, v))
        try:
            with open(tr_path, "rb") as f:
                db.storage.from_("brutos").upload(cache, f.read(), {"content-type": "application/json", "upsert": "true"})
        except Exception as e:
            print("transcrição não guardada:", e)
    tr = json.load(open(tr_path)) if os.path.exists(tr_path) else {}
    palavras, _removidos, frases = editor.limpar(tr)
    return (frases, palavras, tr) if completa else frases


@app.function(secrets=segredos, cpu=4.0, memory=4096, timeout=60 * 15)
def detectar_falas(video_id: str):
    """Prévia de "Hooks e CTAs": transcreve o bruto e marca os ganchos e CTAs que a pessoa FALOU (com tempos)."""
    import datetime
    db = _db()
    v = db.table("videos").select("*").eq("id", video_id).single().execute().data
    sys.path.insert(0, _editor_dir())
    import editor  # noqa: E402
    try:
        with tempfile.TemporaryDirectory() as tmp:
            bruto = os.path.join(tmp, "bruto" + (pathlib.Path(v["bruto_path"]).suffix or ".mp4"))
            _baixar_video(db, "brutos", v["bruto_path"], bruto)
            frases = _transcrever(db, v, bruto, editor)
            hooks, ctas, fonte = _detectar_hooks_ctas(frases, editor.duration(bruto))
        r = lambda xs, p: [{"id": f"{p}{k + 1}", "texto": x["texto"].strip(), "s": round(x["s"], 2), "e": round(x["e"], 2)} for k, x in enumerate(xs)]
        det = {"status": "pronta", "hooks": r(hooks, "h"), "ctas": r(ctas, "c"), "fonte": fonte, "frases": len(frases),
               "em": datetime.datetime.now(datetime.timezone.utc).isoformat()}
    except Exception as e:
        det = {"status": "erro", "erro": str(e)[:300]}
    _status(db, video_id, deteccao=det)
    return det


@app.function(secrets=segredos, cpu=4.0, memory=8192, timeout=60 * 120)   # vídeos de 5 min com 7-9 versões
def editar(video_id: str):
    db = _db()
    v = db.table("videos").select("*").eq("id", video_id).single().execute().data
    opcoes = v.get("opcoes") or {}
    perfil = db.table("profiles").select("regras").eq("id", v["owner_id"]).single().execute().data or {}
    regras = perfil.get("regras") or {}
    # estilo escolhido no envio (ou o padrão da conta): versão atual vira o perfil da edição
    q = db.table("estilo_atual").select("*").eq("owner_id", v["owner_id"])
    q = q.eq("estilo_id", v["estilo_id"]) if v.get("estilo_id") else q.eq("slug", "clean")
    estilo = (q.limit(1).execute().data or [{}])[0]
    perfil_estilo = estilo.get("perfil") or {}
    regras = {**regras, **perfil_estilo}
    produto_id = v.get("produto_id") or opcoes.get("produto_id")
    produto = {}
    if produto_id:
        # o app pode mandar o id do banco (uuid) ou o apelido local do produto (ex.: "camisas-gremio")
        import re as _re
        campo = "id" if _re.fullmatch(r"[0-9a-fA-F-]{36}", str(produto_id)) else "slug"
        produto = (db.table("produtos").select("*").eq("owner_id", v["owner_id"]).eq(campo, produto_id)
                   .limit(1).execute().data or [{}])[0]
        produto_id = produto.get("id")
    sys.path.insert(0, _editor_dir())
    import editor  # noqa: E402  (o mesmo editor.py usado hoje, com as regras fixas)

    and_ = None
    with tempfile.TemporaryDirectory() as tmp:
        try:
            _etapa(db, video_id, "upload")
            and_ = _Andamento(db, video_id)
            mb = float((opcoes or {}).get("mb") or 50)
            and_.fase("preparando", esperado_s=max(5, mb / 15))
            ext = pathlib.Path(v["bruto_path"]).suffix or ".mp4"
            bruto = os.path.join(tmp, f"bruto{ext}")
            _baixar_video(db, "brutos", v["bruto_path"], bruto)
            pasta_imgs = os.path.join(tmp, "imagens")
            imagens = _baixar_imagens_produto(db, produto_id, pasta_imgs)   # só as imagens DESTE produto
            categorias = _carregar_categorias(db, v["owner_id"])            # categorias criadas pela pessoa (ex.: "Oficial")
            dur_bruto = editor.duration(bruto)

            and_.fase("transcricao", esperado_s=max(10, dur_bruto * 0.6))
            frases, palavras, _tr = _transcrever(db, v, bruto, editor, completa=True)   # sem as tentativas erradas
            tr_path, plano_path, saida_padrao = editor.paths(bruto)

            and_.fase("cortes", esperado_s=max(5, dur_bruto * 0.15))
            editor.plan(bruto)
            plano = json.load(open(plano_path))
            vel = float(regras.get("velocidade", 1.1))
            plano["velocidade"] = vel
            # headline OPCIONAL: "sem" = nenhum texto na tela; "manual" = texto e posição da pessoa;
            # "auto" = a IA usa o gancho falado (primeira frase) se a pessoa não escreveu nada.
            hl = opcoes.get("headline") or {}
            modo = hl.get("modo") or ("sem" if v.get("headline_ativa") is False else "auto")
            tit = dict(plano.get("titulo") or {})
            if modo == "sem" or v.get("headline_ativa") is False:
                tit.update(texto="", ativo=False)
            else:
                texto = _sem_ponto(v.get("headline") or hl.get("texto") or "")
                if not texto and modo == "auto" and frases:
                    # automática: chamada CURTA a partir do gancho (não a frase falada inteira)
                    texto = _headlines([frases[0]["texto"]], produto.get("nome") or v.get("produto") or "",
                                       " ".join(f["texto"] for f in frases))[0]
                tit.update(texto=texto, ativo=bool(texto))
                x, y = v.get("headline_x", hl.get("x")), v.get("headline_y", hl.get("y"))
                if x is not None: tit["x"] = float(x)
                if y is not None: tit["y"] = float(y)
                if texto and not v.get("headline"):
                    _status(db, video_id, headline=texto)
            plano["titulo"] = tit
            plano["estilo"] = {"nome": estilo.get("nome"), "versao": estilo.get("n"), "perfil": perfil_estilo,
                               "regras": estilo.get("regras") or []}
            # reação de surpresa no início: só quando pedida para este vídeo (ou o estilo manda "sempre")
            surpresa = bool(opcoes.get("surpresa") or opcoes.get("unboxing")
                            or perfil_estilo.get("surpresa_no_inicio", perfil_estilo.get("uau_no_inicio")) in (True, "sempre"))
            if plano.get("momentos_surpresa") and not surpresa:
                _status(db, video_id, surpresas=plano["momentos_surpresa"][:3])   # só sugere na Aprovação
            # opção "ganchos do meio": vem dentro de combinacoes.meio (tela de Hooks e CTAs) ou em opcoes.ganchos_do_meio
            n_meio = int(opcoes.get("ganchos_do_meio") or (opcoes.get("combinacoes") or {}).get("meio") or 0) \
                if not v.get("origem_id") else 0
            combos, ganchos, _ctas = _combinacoes(plano, frases, v.get("combinacoes") or opcoes.get("combinacoes"),
                                                  plano["duracao_original"], v.get("deteccao"), meio=min(n_meio, 6),
                                                  surpresas=plano.get("momentos_surpresa") or (),
                                                  produto=produto.get("nome") or v.get("produto") or "",
                                                  alvo=(v.get("hook_idx"), v.get("cta_idx")) if v.get("origem_id") else None)
            # headline automática: cada versão usa o SEU gancho falado (não o primeiro da gravação)
            hl_auto = (modo == "auto" and v.get("headline_ativa") is not False
                       and not (v.get("headline") or hl.get("texto") or "").strip())
            heads = (_headlines([g["texto"] for g in ganchos], produto.get("nome") or v.get("produto") or "",
                                " ".join(f["texto"] for f in frases)) if hl_auto and ganchos else [])
            if v.get("origem_id"):   # refazendo UMA versão (recusada): só a combinação dela
                combos = [c for c in combos if c[1] == v.get("hook_idx") and c[2] == v.get("cta_idx")][:1] or combos[:1]
            elif len(combos) > 1 and (db.table("videos").select("id").eq("origem_id", video_id).limit(1).execute().data):
                combos = combos[:1]   # as outras versões já existem: refaz só a deste vídeo
            if len(combos) > 1:
                _status(db, video_id, variante=f"{len(combos)} combinações")
                # cada versão extra vira um vídeo próprio e é editada AO MESMO TEMPO, cada uma na sua máquina
                # (antes era uma depois da outra e 9 x 9 = 81 versões passavam do tempo máximo de 45 min)
                combos = _versoes_em_paralelo(db, v, combos, ganchos, _ctas, produto_id) or combos

            # PEDIR AJUSTE: o que a pessoa escreveu na Aprovação vale para a versão refeita
            ajustes_feitos = []
            if combos and v.get("versao", 1) > 1:
                try:
                    pedidos = [c["texto"] for c in (db.table("comentarios").select("texto,created_at").eq("video_id", video_id)
                                                    .order("created_at").execute().data or []) if (c.get("texto") or "").strip()]
                    r0, h0, c0, tr0 = combos[0]
                    tr1, ajustes_feitos = _aplicar_ajustes(tr0, palavras, pedidos, vel)
                    combos = [(r0, h0, c0, tr1)] + list(combos[1:])
                    print("ajustes pedidos aplicados:", ajustes_feitos)
                except Exception as e:
                    print("ajustes pedidos não aplicados:", e)
            and_.fase("montagem", esperado_s=5)
            run_original, versao_pc_original = editor.run, editor.versao_pc
            editor.versao_pc = lambda *a, **k: None   # a cópia "para o PC" não é usada aqui (só se passar do limite)
            n = len(combos)
            for k, (rotulo, hi, ci, trechos) in enumerate(combos):
                total = sum(t["e"] - t["s"] for t in trechos) / vel + 0.1   # duração esperada do vídeo final (s)
                and_.fase("render", esperado_s=max(30, total * 6), de=50 + 45 * k / n, ate=50 + 45 * (k + 1) / n)
                # 1ª parte: trechos montados um a um (35%); 2ª: exportação final com título/imagens/sons (65%)
                editor.progresso_trechos = lambda f: and_.fracao(0.35 * f)
                editor.run = _ffmpeg_com_progresso(run_original, total, lambda f: and_.fracao(0.35 + 0.65 * f))
                p = dict(plano, trechos=trechos)
                if hl_auto and hi is not None and hi < len(heads) and heads[hi]:
                    p["titulo"] = dict(plano["titulo"], texto=heads[hi], ativo=True)
                # imagens do produto: as que a pessoa posicionou na Aprovação ou a sugestão pelos gatilhos falados
                linha = v if k == 0 else {}
                if linha.get("imagens_ajustadas") and linha.get("imagens") is not None:
                    itens = _ajustadas(linha["imagens"], imagens)
                else:
                    itens = _sugerir_imagens(trechos, palavras, frases, imagens, produto, vel, categorias)
                p["sobreposicoes"] = _sobreposicoes(itens)
                json.dump(p, open(plano_path, "w"), ensure_ascii=False, indent=1)
                saida = saida_padrao.replace(".mp4", f"_{k + 1}.mp4")
                try:
                    editor.render(bruto, saida, images_root=pasta_imgs, surpresa=surpresa)
                finally:
                    editor.run = run_original
                and_.fase("finalizando", esperado_s=20)
                envio = _caber_no_limite(editor, saida, versao_pc_original)

                alvo_id = video_id
                if k > 0:  # cada combinação extra vira um vídeo próprio na tela de aprovação
                    novo = {kk: v[kk] for kk in ("owner_id", "titulo", "produto", "headline", "opcoes", "bruto_path", "estilo_id")}
                    novo.update(titulo=f"{v['titulo']} · {rotulo}", origem_id=video_id, produto_id=produto_id,
                                hook_idx=hi, cta_idx=ci, variante=rotulo, status="editando", versao=1)
                    alvo_id = db.table("videos").insert(novo).execute().data[0]["id"]
                versao = v["versao"] if k == 0 else 1
                destino = f"{v['owner_id']}/{alvo_id}/v{versao}.mp4"
                destino = _subir_video(db, "editados", destino, envio)   # "r2:..." quando foi para o R2
                extra = {"variante": rotulo, "hook_idx": hi, "cta_idx": ci} if rotulo else {}
                # qual gancho este vídeo usou: alimenta o ranking "Em alta" (views por gancho e por época)
                gtxt = (ganchos[hi]["texto"] if hi is not None and hi < len(ganchos) else None) or p["titulo"].get("texto") or (frases[0]["texto"] if frases else None)
                if gtxt: extra["gancho_texto"] = gtxt.strip()[:300]
                if hl_auto and p["titulo"].get("texto"): extra["headline"] = p["titulo"]["texto"].strip()[:300]
                if alvo_id == video_id:
                    and_.parar()   # este já está pronto; as outras versões seguem sem mexer nele
                _status(db, alvo_id, status="aprovacao", etapa=len(ETAPAS) - 1, progresso=100, editado_path=destino,
                        estilo_id=estilo.get("estilo_id"), estilo_versao=estilo.get("n"), produto_id=produto_id,
                        duracao_bruto=editor.duration(bruto), duracao_final=editor.duration(saida),
                        stats={"cortes": len(trechos), "imagens": len(itens), "sons": len(itens)},
                        imagens=[{kk: vv for kk, vv in i.items() if kk != "arquivo"} for i in itens],
                        imagens_ajustadas=bool(linha.get("imagens_ajustadas")) and k == 0,
                        erro=None, **extra)
                try:  # legenda/descrição/hashtags no jeito das referências de "Ganchos e Legendas"
                    fala = " ".join(f["texto"] for f in frases if any(t["s"] <= f["s"] < t["e"] for t in trechos))
                    _status(db, alvo_id, **_escrever_textos(db, v, produto, fala))
                except Exception as e:
                    print("textos não gerados:", e)
        except Exception as e:  # deixa o erro visível na tela da fila
            if and_:
                and_.parar()
            _status(db, video_id, status="erro", erro=str(e)[:500])
            raise
        finally:
            if and_:
                and_.parar()


# ---------------------------------------------------------------- legendas no jeito das referências

def _referencias_texto(db, owner_id, produto_id, tipo, n=8):
    """Exemplos de 'Ganchos e Legendas': do produto primeiro, com estrela antes, depois os gerais."""
    q = db.table("textos_referencia").select("texto, produto_id, destaque").eq("owner_id", owner_id).eq("tipo", tipo)
    linhas = q.order("destaque", desc=True).order("created_at", desc=True).limit(60).execute().data or []
    peso = lambda r: (4 if produto_id and r["produto_id"] == produto_id else 2 if r["produto_id"] is None else 0) + (1 if r["destaque"] else 0)
    return [r["texto"] for r in sorted((r for r in linhas if r["produto_id"] in (None, produto_id)), key=peso, reverse=True)[:n]]


def _escrever_textos(db, v, produto, fala):
    """Legenda, descrição e hashtags escritas com as referências do Eduardo como exemplo (few-shot)."""
    refs = {t: _referencias_texto(db, v["owner_id"], produto.get("id"), t) for t in ("legenda", "descricao", "hashtags", "cta", "gancho")}
    if os.environ.get("ANTHROPIC_API_KEY"):
        try:
            import anthropic
            exemplos = "\n".join(f"<{t}>\n" + "\n---\n".join(xs) + f"\n</{t}>" for t, xs in refs.items() if xs)
            msg = anthropic.Anthropic().messages.create(model="claude-sonnet-5-5", max_tokens=1200, messages=[{"role": "user", "content":
                f"Você escreve os textos de posts de TikTok/Reels para o criador abaixo. Produto: {produto.get('nome') or v.get('produto')}.\n"
                f"Gancho do vídeo: {v.get('headline')}\nFala do vídeo: {fala[:2500]}\n\n"
                "Exemplos reais do criador (copie o JEITO: tamanho, emojis, caixa alta, perguntas, abertura, quantidade e tipo de hashtags; "
                "não copie as frases):\n" + exemplos + "\n\nNada genérico: cite detalhes reais que aparecem na fala. "
                "Responda só JSON: {\"legenda\": \"...\", \"descricao\": \"...\", \"hashtags\": [\"#...\"]}"}])
            txt = _texto_ia(msg)
            d = json.loads(txt[txt.index("{"): txt.rindex("}") + 1])
            return {"legenda": d["legenda"], "descricao": d["descricao"], "hashtags": d["hashtags"][:10]}
        except Exception as e:
            print("textos por IA falharam:", e)
    tags = []
    for linha in refs["hashtags"]:
        tags += [w for w in linha.split() if w.startswith("#") and w not in tags]
    cta = (refs["cta"] or [""])[0]   # só CTA cadastrada pela pessoa; nada inventado
    return {"legenda": v.get("headline") or produto.get("nome", ""), "descricao": f"{fala[:180].strip()}..." + (f" {cta}." if cta else ""),
            "hashtags": tags[:6]}


@app.function(secrets=segredos, timeout=120)
def escrever_roteiro(roteiro_id: str):
    """Roteiros (opcional): escreve o meio do vídeo com as palavras e as imagens do produto."""
    db = _db()
    r = db.table("roteiros").select("*").eq("id", roteiro_id).single().execute().data
    produto = db.table("produtos").select("nome, descricao, palavras").eq("id", r["produto_id"]).single().execute().data
    rotulos = [x["rotulo"] for x in db.table("produto_imagens").select("rotulo").eq("produto_id", r["produto_id"]).execute().data or []]
    corpo = r.get("corpo") or ""
    if os.environ.get("ANTHROPIC_API_KEY") and not corpo:
        import anthropic
        msg = anthropic.Anthropic().messages.create(model="claude-sonnet-5-5", max_tokens=800, messages=[{"role": "user", "content":
            f"Escreva o MEIO de um roteiro de vídeo curto (entre o gancho e o CTA) para {produto['nome']} ({produto.get('descricao') or ''}). "
            f"Palavras do produto: {', '.join(produto.get('palavras') or [])}. Imagens disponíveis: {', '.join(sorted(set(rotulos))) or 'nenhuma'}. "
            "Se houver imagens 'falso', inclua o momento de apontar para os lados dizendo 'falso'. 4 passos curtos numerados, em português, "
            "do jeito que se fala. Ganchos que serão usados: " + " | ".join(r["ganchos"]) + ". CTAs: " + " | ".join(r["ctas"])}])
        corpo = _texto_ia(msg).strip()
    db.table("roteiros").update({"corpo": corpo}).eq("id", roteiro_id).execute()
    return corpo


# ---------------------------------------------------------------- análise completa de referência
def _cortes_de_cena(video, limiar=0.3):
    r = subprocess.run(["ffmpeg", "-hide_banner", "-i", video, "-vf", f"select='gt(scene,{limiar})',showinfo",
                        "-f", "null", "-"], capture_output=True, text=True)
    import re
    return [float(m) for m in re.findall(r"pts_time:([0-9.]+)", r.stderr)]


def _frames(video, duracao, pasta, n=8):
    os.makedirs(pasta, exist_ok=True)
    out = []
    for i in range(n):
        t = duracao * (i + 0.5) / n
        f = os.path.join(pasta, f"f{i}.jpg")
        subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{t:.2f}", "-i", video, "-frames:v", "1", "-vf", "scale=540:-2", f, "-y"])
        if os.path.exists(f):
            out.append((t, f))
    return out


@app.function(secrets=segredos, cpu=4.0, memory=8192, timeout=60 * 20)
def analisar_referencia(referencia_id: str):
    """Registra tudo do vídeo de referência: fala, cortes, pausas, legendas (fonte, tamanho, cor, posição),
    headline, imagens e sons. Grava em referencias.analise e cria sugestões de regra para o estilo."""
    import base64
    db = _db()
    r = db.table("referencias").select("*").eq("id", referencia_id).single().execute().data
    sys.path.insert(0, _editor_dir())
    import editor  # noqa: E402
    with tempfile.TemporaryDirectory() as tmp:
        video = os.path.join(tmp, "ref" + (pathlib.Path(r["storage_path"]).suffix or ".mp4"))
        with open(video, "wb") as f:
            f.write(db.storage.from_("referencias").download(r["storage_path"]))
        dur = editor.duration(video)
        editor.transcribe(video)
        tr_path = editor.paths(video)[0]
        frases = (json.load(open(tr_path)).get("frases") or []) if os.path.exists(tr_path) else []
        cortes = _cortes_de_cena(video)
        pausas = [round(e - s, 2) for s, e in editor.silences(video)] if hasattr(editor, "silences") else []
        analise = {
            "duracao_s": round(dur, 1),
            "transcricao": [{"t": round(f["s"], 1), "texto": f["texto"]} for f in frases],
            "ritmo": {"cortes_por_min": round(len(cortes) / max(dur / 60, 0.01), 1), "pausa_max_s": max(pausas or [0]),
                      "plano_medio_s": round(dur / max(len(cortes) + 1, 1), 2), "velocidade": "medir"},
            "cortes_em": [round(c, 2) for c in cortes],
        }
        if os.environ.get("ANTHROPIC_API_KEY"):   # visão: fonte, posição, cor, imagens sobrepostas, sons implícitos
            import anthropic
            conteudo = []
            for t, f in _frames(video, dur, os.path.join(tmp, "frames")):
                conteudo += [{"type": "text", "text": f"Frame em {t:.1f}s"},
                             {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                                          "data": base64.b64encode(open(f, "rb").read()).decode()}}]
            conteudo.append({"type": "text", "text":
                "Estes são frames de um vídeo de referência de TikTok. Transcrição:\n"
                + "\n".join(f"[{x['t']}s] {x['texto']}" for x in analise["transcricao"])
                + f"\nCortes de cena em: {analise['cortes_em']}\n"
                "Descreva o estilo de edição. Responda só JSON com as chaves: resumo, legendas{usa,fonte,tamanho,cor,contorno,"
                "posicao,palavras_por_tela,estilo}, headline{texto,ate_s,posicao,emoji}, imagens[{t,lado,inclinacao,duracao_s,o_que}], "
                "sons[{t,som,gatilho}], camera, regras[] (regras curtas em português que um editor deve seguir para imitar este estilo)."})
            msg = anthropic.Anthropic().messages.create(model="claude-sonnet-5-5", max_tokens=3000,
                                                        messages=[{"role": "user", "content": conteudo}])
            txt = _texto_ia(msg)
            try:
                analise.update(json.loads(txt[txt.index("{"): txt.rindex("}") + 1]))
            except ValueError:
                analise["resumo"] = txt[:500]
        analise["status"] = "pronta"
        db.table("referencias").update({"analise": analise, "transcricao": " ".join(f["texto"] for f in frases),
                                        "analisado_em": __import__("datetime").datetime.now(__import__("datetime").timezone.utc).isoformat(), "modelo": "whisper + ffmpeg" + (" + claude" if os.environ.get("ANTHROPIC_API_KEY") else "")}
                                       ).eq("id", referencia_id).execute()
        if r.get("estilo_id"):
            for k, regra in enumerate(analise.get("regras") or []):
                db.table("sugestoes").insert({
                    "owner_id": r["owner_id"], "estilo_id": r["estilo_id"], "referencia_id": referencia_id, "tipo": "aprovacao",
                    "comentario": f"Nova referência analisada: {r['nome']}",
                    "proposta": {"texto": regra, "regra": {"id": f"ref-{referencia_id[:8]}-{k}", "texto": regra,
                                                           "tipo": "preferencia", "origem": r["nome"]}}}).execute()


@app.function(secrets=segredos, cpu=0.25, memory=512, timeout=120, schedule=modal.Period(minutes=1))
def vigiar():
    """A cada 1 min: avisa que o editor está ligado (tela Fila mostra "Ligado") e manda editar
    cada vídeo que estiver na fila, cada um na sua máquina. Funciona junto com o editor do PC:
    cada vídeo é pego por um só (troca fila -> editando só se ninguém pegou antes)."""
    import time
    db = _db()
    agora = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())
    db.table("config_robo").upsert({"chave": "editor_visto_em", "valor": agora}, on_conflict="chave").execute()
    fila = (db.table("videos").select("id,status").in_("status", ["fila", "recusado"])
            .order("created_at").limit(20).execute().data or [])
    for v in fila:
        pegou = (db.table("videos").update({"status": "editando", "etapa": 0, "progresso": 0})
                 .eq("id", v["id"]).eq("status", v["status"]).execute().data)
        if pegou:
            editar.spawn(v["id"])
    # prévia de ganchos/CTAs pedida na tela de envio: transcreve e marca o que foi falado
    pedidos = (db.table("videos").select("id").eq("deteccao->>status", "pedida").limit(20).execute().data or [])
    for d in pedidos:
        pegou = (db.table("videos").update({"deteccao": {"status": "lendo"}}).eq("id", d["id"])
                 .eq("deteccao->>status", "pedida").execute().data)
        if pegou:
            detectar_falas.spawn(d["id"])
    return len(fila)


@app.function(secrets=segredos)
@modal.fastapi_endpoint(method="POST")
def enfileirar(body: dict):
    """Chamado pelo app quando o upload termina ou quando o vídeo é recusado com comentário."""
    from fastapi import HTTPException
    token = (body or {}).get("token")
    if token != os.environ["WORKER_TOKEN"]:
        raise HTTPException(status_code=401, detail="token inválido")
    video_id = body["video_id"]
    _status(_db(), video_id, status="fila", etapa=0, progresso=0)
    vigiar.spawn()   # o vigia pega o vídeo da fila (marca "editando") e começa na hora
    return {"ok": True}


@app.function(secrets=segredos)
@modal.fastapi_endpoint(method="POST")
def analisar(body: dict):
    """Chamado pelo app quando uma referência termina de subir."""
    from fastapi import HTTPException
    if (body or {}).get("token") != os.environ["WORKER_TOKEN"]:
        raise HTTPException(status_code=401, detail="token inválido")
    call = analisar_referencia.spawn(body["referencia_id"])
    return {"ok": True, "call_id": call.object_id}


@app.function(secrets=segredos)
@modal.fastapi_endpoint(method="POST")
def roteiro(body: dict):
    """Chamado pelo app quando um roteiro é salvo sem o meio escrito."""
    from fastapi import HTTPException
    if (body or {}).get("token") != os.environ["WORKER_TOKEN"]:
        raise HTTPException(status_code=401, detail="token inválido")
    return {"ok": True, "corpo": escrever_roteiro.remote(body["roteiro_id"])}
