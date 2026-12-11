"""Confere o editor NOVO num vídeo real da plataforma, SEM publicar nada e SEM gravar nada no banco.
Monta as versões (gancho + corpo + CTA) com o código desta pasta, exporta cada uma e transcreve o vídeo exportado,
para ver o que ficou de verdade no áudio. Roda na nuvem do Modal como execução avulsa (modal run, não é deploy):

    .venv\\Scripts\\python -m modal run testes/conferir_video_real.py --video-id <id do vídeo original>

Mostra, para cada versão: a ordem das partes, a transcrição do vídeo exportado e a duração."""
import json, os, sys, tempfile, pathlib

import modal

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
import modal_app as M  # noqa: E402  (mesma imagem, mesmos segredos e o editor desta pasta)

app = modal.App("editaja-conferir-video-real", image=M.image.add_local_file(
    str(pathlib.Path(__file__).resolve().parent.parent / "modal_app.py"), "/root/modal_app.py"))


@app.function(secrets=M.segredos, cpu=4.0, memory=8192, timeout=60 * 40)
def versao(video_id: str, k: int):
    sys.path.insert(0, "/editor")
    import editor
    N = M
    db = N._db()
    v = db.table("videos").select("*").eq("id", video_id).single().execute().data
    with tempfile.TemporaryDirectory() as tmp:
        bruto = os.path.join(tmp, "bruto" + (pathlib.Path(v["bruto_path"]).suffix or ".mp4"))
        N._baixar_video(db, "brutos", v["bruto_path"], bruto)
        frases, _p, _tr = N._transcrever(db, v, bruto, editor, completa=True)   # só LÊ o cache da transcrição
        editor.plan(bruto)
        plano = json.load(open(editor.paths(bruto)[1]))
        opcoes = v.get("opcoes") or {}
        meio = int(opcoes.get("ganchos_do_meio") or (opcoes.get("combinacoes") or {}).get("meio") or 0)
        combos, hooks, ctas = N._combinacoes(plano, frases, {"automatico": True, "modo": "todas"},
                                             plano["duracao_original"], None, meio=min(meio, 6),
                                             surpresas=plano.get("momentos_surpresa") or (), produto=v.get("produto") or "")
        if k >= len(combos):
            return None
        rotulo, hi, ci, trechos = combos[k]
        plano["trechos"] = trechos
        plano["titulo"] = {"texto": "", "ativo": False}
        json.dump(plano, open(editor.paths(bruto)[1], "w"), ensure_ascii=False)
        saida = os.path.join(tmp, f"v{k}.mp4")
        editor.versao_pc = lambda *a, **kw: None
        editor.render(bruto, saida)
        dur = editor.duration(saida)
        editor.transcribe(saida)                                            # o que ficou de verdade no vídeo
        final = json.load(open(editor.paths(saida)[0]))
        return {"versao": rotulo or "única", "total": len(combos), "duracao": round(dur, 1),
                "capa": plano.get("capa"),
                "partes": [f"{t['s']:.1f}-{t['e']:.1f} " + " ".join(f["texto"] for f in frases if f["e"] > t["s"] + 0.2
                                                                      and f["s"] < t["e"] - 0.2)[:110] for t in trechos],
                "falado_no_video": [f["texto"] for f in final.get("frases", [])]}


@app.local_entrypoint()
def main(video_id: str, max_versoes: int = 10):
    for r in versao.map([video_id] * max_versoes, range(max_versoes)):
        if not r:
            continue
        print(f"\n================ {r['versao']} ({r['duracao']} s; {r['total']} versões no total; capa {r['capa']})")
        print("PARTES:"); [print("   ", p) for p in r["partes"]]
        print("FALADO NO VÍDEO EXPORTADO:"); [print("   ", f) for f in r["falado_no_video"]]
