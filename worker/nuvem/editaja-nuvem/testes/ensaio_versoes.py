"""Ensaio de reedição de versões reais, SEM gravar nada no vídeo da pessoa (execução avulsa do Modal, não é deploy):

    .venv\\Scripts\\python -m modal run testes/ensaio_versoes.py --origem <id do vídeo original> --versoes <id1,id2>

Com o editor DESTA pasta: transcreve o bruto de novo (sem usar nem gravar o cache), monta o plano, escolhe a mesma
combinação de cada versão (gancho/CTA fixos dela), aplica os pedidos de ajuste escritos na Aprovação, exporta e
transcreve o vídeo final. Guarda tudo em _tmp_diag ("ensaio-<origem>"): palavras do bruto com tempo, o que saiu,
os ajustes feitos e as palavras do vídeo final, para conferir palavra por palavra antes de publicar."""
import json, os, sys, tempfile, pathlib

import modal

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
import modal_app as M  # noqa: E402

app = modal.App("editaja-ensaio-versoes", image=M.image.add_local_file(
    str(pathlib.Path(__file__).resolve().parent.parent / "modal_app.py"), "/root/modal_app.py"))


def _pal(ws):
    return [[w["w"], round(w["s"], 2), round(w["e"], 2), round(w.get("p", 1.0), 2)] + (["E2"] if w.get("escuta2") else [])
            for w in ws or []]


@app.function(secrets=M.segredos, cpu=8.0, memory=8192, timeout=60 * 40)
def ensaio(origem: str, versoes: list):
    sys.path.insert(0, "/editor")
    import editor
    db = M._db()
    v = db.table("videos").select("*").eq("id", origem).single().execute().data
    out = {"origem": origem, "versoes": []}
    with tempfile.TemporaryDirectory() as tmp:
        bruto = os.path.join(tmp, "bruto" + (pathlib.Path(v["bruto_path"]).suffix or ".mp4"))
        M._baixar_video(db, "brutos", v["bruto_path"], bruto)
        editor.transcribe(bruto, dicas=M._dicas_transcricao(db, v))
        tr = json.load(open(editor.paths(bruto)[0]))
        palavras, removidos, frases = editor.limpar(tr)
        editor.plan(bruto)
        plano = json.load(open(editor.paths(bruto)[1]))
        vel = 1.1
        plano["velocidade"] = vel
        plano["titulo"] = dict(plano.get("titulo") or {}, texto="", ativo=False)
        dur = plano["duracao_original"]
        out.update(palavras_bruto=_pal(tr.get("palavras")), removidos=removidos, escuta2=tr.get("escuta2"),
                   frases=[[round(f["s"], 2), round(f["e"], 2), f["texto"]] for f in frases])
        editor.versao_pc = lambda *a, **k: None
        for vid in versoes:
            f = db.table("videos").select("*").eq("id", vid).single().execute().data
            combos, hooks, ctas = M._combinacoes(plano, frases, f.get("combinacoes"), dur, None, meio=0)
            esc = [c for c in combos if c[1] == f.get("hook_idx") and c[2] == f.get("cta_idx")][:1] or combos[:1]
            rot, hi, ci, trechos = esc[0]
            pedidos = [c["texto"] for c in (db.table("comentarios").select("texto,created_at").eq("video_id", vid)
                                            .order("created_at").execute().data or []) if (c.get("texto") or "").strip()]
            trechos2, feitos = M._aplicar_ajustes(trechos, palavras, pedidos, vel)
            p = dict(plano, trechos=trechos2, sobreposicoes=[])
            json.dump(p, open(editor.paths(bruto)[1], "w"), ensure_ascii=False, indent=1)
            saida = os.path.join(tmp, f"ensaio_{vid[:8]}.mp4")
            editor.render(bruto, saida)
            editor.transcribe(saida)
            final = json.load(open(editor.paths(saida)[0]))
            out["versoes"].append({"id": vid, "titulo": f["titulo"], "rotulo": rot, "gancho": hooks[hi] if hi is not None else None,
                                   "pedidos": pedidos, "ajustes": feitos, "trechos": trechos2,
                                   "duracao": editor.duration(saida), "palavras_final": _pal(final.get("palavras"))})
    return out


@app.function(secrets=M.segredos, timeout=300)
def salvar(nome: str, dado: dict):
    M._db().table("_tmp_diag").upsert({"nome": nome, "dado": dado}).execute()


@app.local_entrypoint()
def main(origem: str, versoes: str):
    r = ensaio.remote(origem, [x for x in versoes.split(",") if x])
    salvar.remote(f"ensaio-{origem}", r)
    for x in r["versoes"]:
        print(f"\n===== {x['titulo']} ({x['duracao']:.1f}s)")
        print("ajustes feitos:", x["ajustes"])
        print("fala final:", " ".join(w[0] for w in x["palavras_final"]))
    print(f"\nguardado em _tmp_diag: ensaio-{origem}")
