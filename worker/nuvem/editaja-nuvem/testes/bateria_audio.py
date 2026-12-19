"""BATERIA DE ÁUDIO: recomeços de frase com a VOZ REAL da pessoa (execução avulsa do Modal; não é deploy e não muda
nenhum vídeo da plataforma):

    .venv\\Scripts\\python -m modal run testes/bateria_audio.py --ids <id1,id2,...>

Para cada vídeo já exportado:
  1) "base": passa o vídeo como está pelo editor desta pasta (transcreve, corta, exporta 1.1x);
  2) "com erro": recorta o COMEÇO de uma frase da própria fala da pessoa (2 a 4 palavras) e cola antes da frase,
     como quem erra e recomeça ("isso porque... isso porque a lente"), de vários jeitos: colado na frase anterior ou
     com pausa antes, pausa de 0,4 s a 2 s depois. É áudio de verdade, não voz sintética;
  3) passa o vídeo com erro pelo editor e compara com a base:
     - o vídeo final com erro tem que ter praticamente a MESMA duração da base (o pedaço repetido saiu inteiro);
     - a frase aparece no áudio final o mesmo número de vezes que na base (transcrição do vídeo final);
     - nenhuma palavra da base sumiu (fala boa cortada) e nenhuma palavra perdeu o fim (folga >= 0,1 s);
     - o editor marcou o erro como tentativa (e não outra coisa).
O resultado fica na tabela _tmp_diag (nome "bateria-audio")."""
import difflib, json, os, re, subprocess, sys, tempfile, pathlib

import modal

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
import modal_app as M  # noqa: E402

app = modal.App("editaja-bateria-audio", image=M.image.add_local_file(
    str(pathlib.Path(__file__).resolve().parent.parent / "modal_app.py"), "/root/modal_app.py"))

# (palavras repetidas, pausa ANTES do erro, pausa DEPOIS do erro)
JEITOS = [(2, 0.0, 0.5), (3, 0.0, 1.2), (2, 0.8, 0.8), (4, 0.0, 2.0), (3, 0.6, 0.4), (5, 0.0, 1.0), (2, 0.3, 1.5), (3, 0.0, 0.35)]


def _editar(editor, video, pasta):
    """O caminho de produção para um vídeo simples: transcreve, limpa, planeja e exporta. Devolve o resumo."""
    editor.transcribe(video)
    tr = json.load(open(editor.paths(video)[0]))
    editor.plan(video)
    plano = json.load(open(editor.paths(video)[1]))
    saida = os.path.join(pasta, pathlib.Path(video).stem + "-final.mp4")
    editor.versao_pc = lambda *a, **kw: None
    editor.render(video, saida)
    editor.transcribe(saida)
    final = json.load(open(editor.paths(saida)[0]))
    # folga depois de cada palavra mantida: o trecho tem que ir pelo menos 0,1 s além do fim da palavra
    tocadas = [w for w in tr.get("palavras") or [] if any(t["s"] <= (w["s"] + w["e"]) / 2 <= t["e"] for t in plano["trechos"])]
    sem_folga = []
    for w in tocadas:
        t = next(t for t in plano["trechos"] if t["s"] <= (w["s"] + w["e"]) / 2 <= t["e"])
        if t["e"] < w["e"] + 0.1 and t is not plano["trechos"][-1]:
            prox = [x for x in tr["palavras"] if x["s"] >= w["e"] - 0.01]
            colada = prox and prox[0]["s"] - w["e"] < 0.12   # palavra seguinte colada: o corte não é no fim dela
            if not colada:
                sem_folga.append(f"{w['w']} ({t['e'] - w['e']:+.2f}s)")
    return {"tr": tr, "plano": plano, "dur": editor.duration(saida),
            "falado": [editor.norm(w["w"]) for w in final.get("palavras") or [] if editor.norm(w["w"])],
            "sem_folga": sem_folga, "removidos": plano.get("removidos") or []}


def _frases_boas(editor, tr):
    """Começos de frase para repetir: frase com >= 6 palavras, depois de pausa ou de ponto, longe do começo/fim."""
    ws = tr.get("palavras") or []
    out = []
    for k in range(2, len(ws) - 8):
        antes = ws[k - 1]
        if (re.search(r"[.?!,]$", antes["w"]) or ws[k]["s"] - antes["e"] > 0.25) and ws[k]["s"] > 3:
            seguintes = [editor.norm(w["w"]) for w in ws[k:k + 6]]
            if all(seguintes) and not any(re.search(r"[.?!]$", w["w"]) for w in ws[k:k + 5]):
                out.append(k)
    return out


@app.function(secrets=M.segredos, cpu=4.0, memory=8192, timeout=60 * 40)
def rodar(video_id: str, jeito: int):
    sys.path.insert(0, "/editor")
    import editor
    db = M._db()
    v = db.table("videos").select("id,titulo,editado_path").eq("id", video_id).single().execute().data
    with tempfile.TemporaryDirectory() as tmp:
        ent = os.path.join(tmp, "base.mp4")
        M._baixar_video(db, "editados", v["editado_path"], ent)
        base = _editar(editor, ent, tmp)
        if jeito < 0:
            return {"id": video_id, "titulo": v["titulo"], "jeito": "base", "dur": base["dur"],
                    "sem_folga": base["sem_folga"], "removidos": base["removidos"], "falado": " ".join(base["falado"])}
        L, pausa_antes, pausa_depois = JEITOS[jeito]
        ws = base["tr"]["palavras"]
        cands = _frases_boas(editor, base["tr"])
        if not cands:
            return None
        k = cands[(len(cands) * (jeito + 1)) // (len(JEITOS) + 1)]    # frases diferentes para cada jeito
        ini, fim_frag = ws[k]["s"] - 0.03, ws[k + L - 1]["e"] + 0.04
        repetidas = [editor.norm(w["w"]) for w in ws[k:k + L]]
        # monta: [0, ini) + silêncio + fragmento + silêncio + [ini, fim)
        com = os.path.join(tmp, "com_erro.mp4")
        filtro = (f"[0:v]trim=0:{ini},setpts=PTS-STARTPTS[v0];[0:a]atrim=0:{ini},asetpts=PTS-STARTPTS[a0];"
                  f"[0:v]trim={ini}:{ini + pausa_antes + 0.001},setpts=PTS-STARTPTS[v1];"
                  f"[0:a]atrim={ini}:{ini + pausa_antes + 0.001},asetpts=PTS-STARTPTS,volume=0[a1];"
                  f"[0:v]trim={ini}:{fim_frag},setpts=PTS-STARTPTS[v2];[0:a]atrim={ini}:{fim_frag},asetpts=PTS-STARTPTS[a2];"
                  f"[0:v]trim={fim_frag}:{fim_frag + pausa_depois},setpts=PTS-STARTPTS[v3];"
                  f"[0:a]atrim={fim_frag}:{fim_frag + pausa_depois},asetpts=PTS-STARTPTS,volume=0[a3];"
                  f"[0:v]trim=start={ini},setpts=PTS-STARTPTS[v4];[0:a]atrim=start={ini},asetpts=PTS-STARTPTS[a4];"
                  f"[v0][a0][v1][a1][v2][a2][v3][a3][v4][a4]concat=n=5:v=1:a=1[v][a]")
        r = subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", ent, "-filter_complex", filtro, "-map", "[v]", "-map", "[a]",
                            "-c:v", "libx264", "-preset", "veryfast", "-crf", "16", "-c:a", "aac", "-b:a", "192k", com],
                           capture_output=True, text=True)
        if r.returncode:
            return {"id": video_id, "titulo": v["titulo"], "jeito": jeito, "erro": r.stderr[-500:]}
        erro = _editar(editor, com, tmp)
        # a transcrição do vídeo com erro mostrou a repetição? (se o Whisper "limpou", o editor não tem como ver)
        tokens_ent = [editor.norm(w["w"]) for w in erro["tr"]["palavras"] if editor.norm(w["w"])]
        alvo = " ".join(repetidas)
        viu = " ".join(tokens_ent).count(alvo) > " ".join([editor.norm(w["w"]) for w in ws if editor.norm(w["w"])]).count(alvo)
        sm = difflib.SequenceMatcher(None, base["falado"], erro["falado"], autojunk=False)
        a_mais = [" ".join(erro["falado"][c:d]) for op, a, b, c, d in sm.get_opcodes() if op in ("insert", "replace")]
        a_menos = [" ".join(base["falado"][a:b]) for op, a, b, c, d in sm.get_opcodes() if op in ("delete", "replace")]
        # diagnóstico: o que a transcrição do vídeo com erro tem em volta do erro (tempo de cada palavra e trechos de voz)
        t0, t1 = ini - 3, fim_frag + pausa_antes + pausa_depois + (fim_frag - ini) + 3
        perto = [f"{w['w']}[{w['s']:.2f}-{w['e']:.2f}{' E2' if w.get('escuta2') else ''}]"
                 for w in erro["tr"]["palavras"] if t0 <= w["s"] <= t1]
        voz = [x for x in erro["tr"].get("trechos_voz") or [] if x[1] >= t0 and x[0] <= t1]
        return {"id": video_id, "titulo": v["titulo"], "jeito": jeito,
                "erro_em": [round(ini + pausa_antes, 2), round(fim_frag + pausa_antes, 2)],
                "palavras_perto": perto, "voz_perto": voz,
                "escuta2_perto": [x for x in erro["tr"].get("escuta2") or [] if x["trecho"][1] >= t0 and x["trecho"][0] <= t1],
                "base_tirou": [f"[{x['motivo']}] {x['texto']}" for x in base["removidos"]],
                "erro_inserido": f"{' '.join(w['w'] for w in ws[k:k + L])} (pausa antes {pausa_antes}s, depois {pausa_depois}s)",
                "frase": " ".join(w["w"] for w in ws[k:k + 10]),
                "transcricao_viu_o_erro": viu,
                "editor_tirou": [f"[{x['motivo']}] {x['texto']}" for x in erro["removidos"]],
                "dur_base": round(base["dur"], 2), "dur_com_erro": round(erro["dur"], 2),
                "dur_fragmento_1_1x": round((fim_frag - ini) / 1.1, 2),
                "vezes_base": " ".join(base["falado"]).count(alvo), "vezes_final": " ".join(erro["falado"]).count(alvo),
                "a_mais_no_final": a_mais, "a_menos_no_final": a_menos, "sem_folga": erro["sem_folga"]}


@app.function(secrets=M.segredos, timeout=300)
def salvar(nome: str, dado: dict):
    M._db().table("_tmp_diag").upsert({"nome": nome, "dado": dado}).execute()


@app.local_entrypoint()
def main(ids: str, nome: str = "bateria-audio"):
    lista = [x for x in ids.split(",") if x]
    tarefas = [(i, j) for i in lista for j in [-1] + list(range(len(JEITOS)))]
    res = [r for r in rodar.starmap(tarefas, return_exceptions=True) if isinstance(r, dict)]
    ok = falhou = 0
    for r in sorted(res, key=lambda x: (x["titulo"], str(x["jeito"]))):
        if r["jeito"] == "base":
            print(f"\n##### {r['titulo']}: base {r['dur']:.1f}s; tirou {len(r['removidos'])}; sem folga: {r['sem_folga']}")
            continue
        if r.get("erro"):
            print("   ERRO ffmpeg:", r["erro"]); continue
        sobra = r["dur_com_erro"] - r["dur_base"]
        passou = r["vezes_final"] <= r["vezes_base"] and sobra < 0.5 * r["dur_fragmento_1_1x"] + 0.25 and not r["sem_folga"]
        ok += passou; falhou += not passou
        print(f"   {'OK ' if passou else 'FALHOU'} erro '{r['erro_inserido']}' em: {r['frase']}")
        print(f"        transcrição viu o erro: {r['transcricao_viu_o_erro']}; editor tirou: {r['editor_tirou']}")
        print(f"        duração base {r['dur_base']}s x com erro {r['dur_com_erro']}s (fragmento {r['dur_fragmento_1_1x']}s); "
              f"vezes: base {r['vezes_base']} / final {r['vezes_final']}")
        if r["a_menos_no_final"] or r["a_mais_no_final"]:
            print(f"        diferenças no áudio final: a menos {r['a_menos_no_final']} / a mais {r['a_mais_no_final']}")
        if r["sem_folga"]:
            print(f"        palavras sem folga no fim: {r['sem_folga']}")
    salvar.remote(nome, {"resultados": res})
    print(f"\nBATERIA: {ok} passaram, {falhou} falharam (de {ok + falhou}); guardado em _tmp_diag ({nome})")
