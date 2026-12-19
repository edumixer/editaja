"""Baixa um caso real para virar teste, SEM mudar nada no vídeo da pessoa (execução avulsa do Modal, não é deploy):

    .venv\\Scripts\\python -m modal run testes/baixar_caso_real.py --video-id <id do vídeo original>

Guarda na tabela _tmp_diag do Supabase (nome = id do vídeo) a transcrição do bruto (cache transcricao-v3.json)
e, para cada versão exportada (original + filhas), a transcrição palavra a palavra do vídeo que foi entregue.
Também diz se o bruto ainda existe (ele some 3 dias depois)."""
import json, os, sys, tempfile, pathlib

import modal

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
import modal_app as M  # noqa: E402

app = modal.App("editaja-baixar-caso-real", image=M.image.add_local_file(
    str(pathlib.Path(__file__).resolve().parent.parent / "modal_app.py"), "/root/modal_app.py"))


def _palavras(tr):
    return [[w["w"], round(w["s"], 2), round(w["e"], 2), round(w.get("p", 1.0), 2)] for w in tr.get("palavras") or []]


@app.function(secrets=M.segredos, cpu=4.0, memory=8192, timeout=60 * 30)
def versao(video_id: str):
    sys.path.insert(0, "/editor")
    import editor
    db = M._db()
    v = db.table("videos").select("id,titulo,variante,editado_path,duracao_final").eq("id", video_id).single().execute().data
    with tempfile.TemporaryDirectory() as tmp:
        arq = os.path.join(tmp, "editado.mp4")
        M._baixar_video(db, "editados", v["editado_path"], arq)
        editor.transcribe(arq)
        tr = json.load(open(editor.paths(arq)[0]))
    return {"id": v["id"], "titulo": v["titulo"], "variante": v["variante"], "duracao": v["duracao_final"],
            "palavras": _palavras(tr)}


@app.function(secrets=M.segredos, timeout=600)
def bruto(video_id: str):
    db = M._db()
    v = db.table("videos").select("*").eq("id", video_id).single().execute().data
    pasta = pathlib.PurePosixPath(v["bruto_path"].removeprefix("r2:")).parent
    try:
        tr = json.loads(db.storage.from_("brutos").download(str(pasta / "transcricao-v4.json")))
    except Exception:
        tr = json.loads(db.storage.from_("brutos").download(str(pasta / "transcricao-v3.json")))
    existe = False
    try:
        if v["bruto_path"].startswith("r2:"):
            M._r2().head_object(Bucket=os.environ["R2_BUCKET"], Key="brutos/" + v["bruto_path"][3:])
            existe = True
    except Exception:
        existe = False
    filhas = db.table("videos").select("id").eq("origem_id", video_id).execute().data
    return tr, existe, [video_id] + [f["id"] for f in filhas]


@app.function(secrets=M.segredos, timeout=600)
def cache_transcricoes():
    """Todas as transcrições guardadas no Storage (brutos/<dono>/<id>/transcricao*.json)."""
    db = M._db()
    out = {}
    for dono in db.storage.from_("brutos").list("", {"limit": 1000}):
        for vid in db.storage.from_("brutos").list(dono["name"], {"limit": 1000}):
            for arq in db.storage.from_("brutos").list(f"{dono['name']}/{vid['name']}", {"limit": 100}):
                if arq["name"].startswith("transcricao") and arq["name"].endswith(".json"):
                    caminho = f"{dono['name']}/{vid['name']}/{arq['name']}"
                    try:
                        out[caminho] = json.loads(db.storage.from_("brutos").download(caminho))
                    except Exception as e:
                        print("não li", caminho, e)
    return out


@app.function(secrets=M.segredos, timeout=300)
def ultimos(n: int):
    db = M._db()
    return [v["id"] for v in db.table("videos").select("id").not_.is_("editado_path", "null")
            .order("created_at", desc=True).limit(n).execute().data]


@app.local_entrypoint()
def main(video_id: str = "", varredura: int = 0):
    if video_id:
        tr, existe, ids = bruto.remote(video_id)
        versoes = list(versao.map(ids))
        print(f"bruto ainda existe: {existe}; versões: {len(versoes)}")
        salvar.remote(video_id, {"transcricao": tr, "bruto_existe": existe, "versoes": versoes})
        print("guardado em _tmp_diag:", video_id)
    if varredura:
        # fala de verdade de vários vídeos (já editados e as transcrições guardadas): serve para conferir que uma
        # regra nova de corte NÃO apaga fala boa
        caches = cache_transcricoes.remote()
        salvar.remote("varredura-cache", caches)
        exportados = [r for r in versao.map(ultimos.remote(varredura), return_exceptions=True) if isinstance(r, dict)]
        salvar.remote("varredura-exportados", {"versoes": exportados})
        print(f"varredura guardada: {len(caches)} transcrições guardadas, {len(exportados)} vídeos exportados")


@app.function(secrets=M.segredos, timeout=300)
def salvar(nome: str, dado: dict):
    M._db().table("_tmp_diag").upsert({"nome": nome, "dado": dado}).execute()
