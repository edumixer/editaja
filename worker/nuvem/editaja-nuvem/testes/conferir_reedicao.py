"""Teste de ÁUDIO de verdade das regras de corte, com a fala real das pessoas (execução avulsa do Modal, não é deploy
e não muda nenhum vídeo):

    .venv\\Scripts\\python -m modal run testes/conferir_reedicao.py --ids <id1,id2,...>   (ou --ultimos 25)

Para cada vídeo já exportado: baixa o vídeo, passa pelo editor desta pasta (transcreve, corta, exporta) e transcreve o
resultado. Mostra o que o editor tirou e confere, no áudio do vídeo novo, que:
  - toda palavra que o editor NÃO marcou para sair continua lá (nada de fala boa cortada, nem fim de palavra comido);
  - as repetições marcadas (ex.: "isso porque... isso porque") não aparecem mais.
O resultado também fica na tabela _tmp_diag (nome "reedicao")."""
import difflib, json, os, sys, tempfile, pathlib

import modal

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
import modal_app as M  # noqa: E402

app = modal.App("editaja-conferir-reedicao", image=M.image.add_local_file(
    str(pathlib.Path(__file__).resolve().parent.parent / "modal_app.py"), "/root/modal_app.py"))


@app.function(secrets=M.segredos, cpu=4.0, memory=8192, timeout=60 * 30)
def reeditar(video_id: str):
    sys.path.insert(0, "/editor")
    import editor
    db = M._db()
    v = db.table("videos").select("id,titulo,editado_path").eq("id", video_id).single().execute().data
    with tempfile.TemporaryDirectory() as tmp:
        ent = os.path.join(tmp, "entrada.mp4")
        M._baixar_video(db, "editados", v["editado_path"], ent)
        editor.transcribe(ent)
        tr = json.load(open(editor.paths(ent)[0]))
        _kept, removidos, _fr = editor.limpar(json.loads(json.dumps(tr)))
        editor.plan(ent)
        sai = os.path.join(tmp, "saida.mp4")
        editor.versao_pc = lambda *a, **kw: None
        editor.render(ent, sai)
        editor.transcribe(sai)
        tr2 = json.load(open(editor.paths(sai)[0]))
    norm = editor.norm
    ent_w = [w["w"] for w in tr.get("palavras") or []]
    sai_w = [w["w"] for w in tr2.get("palavras") or []]
    # o que devia ficar = entrada sem as palavras que o editor marcou para sair
    fora = set()
    for r in removidos:
        for k, w in enumerate(tr.get("palavras") or []):
            if w["s"] >= r["s"] - 0.01 and w["e"] <= r["e"] + 0.01:
                fora.add(k)
    devia = [norm(w) for k, w in enumerate(ent_w) if k not in fora and norm(w)]
    ficou = [norm(w) for w in sai_w if norm(w)]
    sm = difflib.SequenceMatcher(None, devia, ficou, autojunk=False)
    faltou = [" ".join(devia[a:b]) for op, a, b, _c, _d in sm.get_opcodes() if op in ("delete", "replace")]
    return {"id": v["id"], "titulo": v["titulo"], "removidos": removidos, "entrada": " ".join(ent_w),
            "saida": " ".join(sai_w), "parecido": round(sm.ratio(), 3), "faltou": faltou}


@app.function(secrets=M.segredos, timeout=300)
def ultimos_ids(n: int):
    db = M._db()
    return [v["id"] for v in db.table("videos").select("id").not_.is_("editado_path", "null")
            .order("created_at", desc=True).limit(n).execute().data]


@app.function(secrets=M.segredos, timeout=300)
def salvar(nome: str, dado: dict):
    M._db().table("_tmp_diag").upsert({"nome": nome, "dado": dado}).execute()


@app.local_entrypoint()
def main(ids: str = "", ultimos: int = 0):
    lista = [x for x in ids.split(",") if x] + (ultimos_ids.remote(ultimos) if ultimos else [])
    res = [r for r in reeditar.map(lista, return_exceptions=True) if isinstance(r, dict)]
    for r in res:
        print(f"\n===== {r['titulo']}  (parecido {r['parecido']})")
        for x in r["removidos"]:
            print(f"   tirou [{x['motivo']}] {x['s']:.1f}s: {x['texto']}")
        for x in r["faltou"]:
            print(f"   ATENÇÃO, sumiu do áudio sem ter sido marcado: {x}")
    salvar.remote("reedicao", {"resultados": res})
    print(f"\n{len(res)} de {len(lista)} vídeos conferidos; guardado em _tmp_diag (reedicao)")
