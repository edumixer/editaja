"""Ensaio de um ENVIO NOVO de um vídeo real, com as opções da tela de envio, SEM gravar nada no vídeo da pessoa
(execução avulsa do Modal, não é deploy; não cria versões na fila dela):

    .venv\\Scripts\\python -m modal run testes/ensaio_envio.py --origem <id do vídeo original> --modos "on3,off3,off0"
    (bruto já apagado: --sem-video, usa a transcrição guardada e confere só pelos tempos, sem exportar)

modo = on/off (opção "tem mais ganchos e CTAs / identificar sozinho" marcada ou não) + número de ganchos do meio
(0 = desligado). Para cada modo faz o que o editor faz num envio novo (transcreve o bruto sem cache, plano, ganchos e
CTAs, ganchos do meio, todas as versões), exporta CADA versão e transcreve o vídeo final. Confere sozinho:
- nenhuma palavra do bruto toca 2 vezes na mesma versão (pelo tempo);
- nenhum corte no meio de uma palavra (a fronteira de cada trecho não cai dentro de uma palavra falada);
- nenhuma sequência de 4 palavras repetida na transcrição do vídeo final;
- nenhuma versão igual ou quase igual a outra.
Guarda tudo em _tmp_diag ("envio-<origem>")."""
import json, os, re, sys, tempfile, pathlib, unicodedata

import modal

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
import modal_app as M  # noqa: E402

app = modal.App("editaja-ensaio-envio", image=M.image.add_local_file(
    str(pathlib.Path(__file__).resolve().parent.parent / "modal_app.py"), "/root/modal_app.py"))


def _pal(ws):
    return [[w["w"], round(w["s"], 2), round(w["e"], 2), round(w.get("p", 1.0), 2)] + (["E2"] if w.get("escuta2") else [])
            for w in ws or []]


def _n(w):
    w = unicodedata.normalize("NFD", w.lower())
    return re.sub(r"[^a-z0-9]", "", "".join(c for c in w if unicodedata.category(c) != "Mn"))


def _conferir(trechos, palavras_bruto, palavras_final):
    """Problemas achados numa versão (lista vazia = limpa)."""
    prob = []
    vistos = {}
    for k, t in enumerate(trechos):
        for i, w in enumerate(palavras_bruto):
            m = (w["s"] + w["e"]) / 2
            if t["s"] <= m < t["e"]:
                if i in vistos and vistos[i] != k:
                    prob.append(f"palavra do bruto toca 2x: '{w['w']}' ({w['s']:.2f}s)")
                vistos.setdefault(i, k)
            for borda in (t["s"], t["e"]):
                if w["s"] + 0.04 < borda < w["e"] - 0.04 and _n(w["w"]):
                    prob.append(f"corte no meio de '{w['w']}' ({w['s']:.2f}-{w['e']:.2f}s, corte {borda:.2f}s)")
    fala = [_n(w[0]) for w in palavras_final if _n(w[0])]
    vistos4 = {}
    for i in range(len(fala) - 3):
        g = tuple(fala[i:i + 4])
        if g in vistos4 and i - vistos4[g] >= 4:
            prob.append("4 palavras repetidas no vídeo final: '" + " ".join(g) + "'")
        vistos4.setdefault(g, i)
    return sorted(set(prob))


def _fora(trechos, frases, palavras_bruto):
    """Frases do bruto (4+ palavras) que NÃO entraram na versão: tentativas tiradas ou fala boa perdida (ler)."""
    out = []
    for f in frases:
        ws = [w for w in palavras_bruto if f["s"] - 0.05 <= (w["s"] + w["e"]) / 2 <= f["e"] + 0.05 and _n(w["w"])]
        if len(ws) < 4:
            continue
        dentro = sum(1 for w in ws if any(t["s"] <= (w["s"] + w["e"]) / 2 < t["e"] for t in trechos))
        if dentro < 0.6 * len(ws):
            out.append(f"{f['s']:.1f}s {f['texto']}")
    return out


@app.function(secrets=M.segredos, cpu=8.0, memory=8192, timeout=60 * 60)
def ensaio(origem: str, modos: list, sem_video: bool = False):
    sys.path.insert(0, "/editor")
    import editor
    db = M._db()
    v = db.table("videos").select("*").eq("id", origem).single().execute().data
    produto = ""
    if v.get("produto_id"):
        try:
            produto = (db.table("produtos").select("nome").eq("id", v["produto_id"]).execute().data or [{}])[0].get("nome") or ""
        except Exception:
            produto = ""
    produto = produto or v.get("produto") or ""
    out = {"origem": origem, "titulo": v["titulo"], "modos": {}}
    with tempfile.TemporaryDirectory() as tmp:
        bruto = os.path.join(tmp, "bruto" + (pathlib.Path(v["bruto_path"]).suffix or ".mp4"))
        if sem_video:
            # o bruto já foi apagado (autoexclusão de 3 dias): usa a transcrição guardada no Storage e não exporta;
            # as conferências são feitas pelo tempo das palavras do bruto em cada trecho de cada versão
            from unittest import mock
            pasta = pathlib.PurePosixPath(v["bruto_path"].removeprefix("r2:")).parent
            tr = None
            for nome in ("transcricao-v4.json", "transcricao-v3.json", "transcricao.json"):
                try:
                    tr = json.loads(db.storage.from_("brutos").download(str(pasta / nome)))
                    out["transcricao_usada"] = nome
                    break
                except Exception:
                    pass
            if tr is None:
                raise RuntimeError("sem transcrição guardada para " + origem)
            json.dump(tr, open(editor.paths(bruto)[0], "w"))
            dur_b = float(v.get("duracao_bruto") or max(w["e"] for w in tr["palavras"]) + 1.0)
            with mock.patch.object(editor, "duration", lambda x: dur_b), mock.patch.object(editor, "detect_capa", lambda x: None), \
                    mock.patch.object(editor, "detectar_surpresas", lambda x, f: []):
                palavras, removidos, frases = editor.limpar(tr)
                editor.plan(bruto)
        else:
            M._baixar_video(db, "brutos", v["bruto_path"], bruto)
            editor.transcribe(bruto, dicas=M._dicas_transcricao(db, v))
            tr = json.load(open(editor.paths(bruto)[0]))
            palavras, removidos, frases = editor.limpar(tr)
            editor.plan(bruto)
        plano0 = json.load(open(editor.paths(bruto)[1]))
        vel = 1.1
        plano0["velocidade"] = vel
        plano0["titulo"] = dict(plano0.get("titulo") or {}, texto="", ativo=False)
        dur = plano0["duracao_original"]
        pb = tr.get("palavras") or []
        out.update(palavras_bruto=_pal(pb), removidos=removidos, escuta2=tr.get("escuta2"),
                   frases=[[round(f["s"], 2), round(f["e"], 2), f["texto"]] for f in frases])
        editor.versao_pc = lambda *a, **k: None
        for modo in modos:
            auto, n_meio = modo.startswith("on"), int(re.sub(r"\D", "", modo) or 0)
            comb = {"automatico": auto, "hooks": [], "ctas": [], "meio": n_meio}
            combos, hooks, ctas = M._combinacoes(plano0, frases, comb, dur, None, meio=min(n_meio, 6),
                                                 surpresas=plano0.get("momentos_surpresa") or (), produto=produto)
            res = {"ganchos": [[round(h["s"], 2), round(h["e"], 2), h["texto"], bool(h.get("meio"))] for h in hooks],
                   "ctas": [[round(c["s"], 2), round(c["e"], 2), c["texto"]] for c in ctas], "versoes": []}
            iguais = [f"{a[0]} = {b[0]}" for i, a in enumerate(combos) for b in combos[i + 1:] if M._quase_igual(a[3], b[3])]
            for k, (rot, hi, ci, trechos) in enumerate(combos):
                if sem_video:   # a fala da versão = as palavras do bruto que tocam em cada trecho, na ordem
                    final = [[w["w"], 0, 0, 1.0] for t in trechos for w in pb if t["s"] <= (w["s"] + w["e"]) / 2 < t["e"]]
                    duracao = sum(t["e"] - t["s"] for t in trechos) / vel + 0.1
                else:
                    p = dict(plano0, trechos=trechos, sobreposicoes=[])
                    json.dump(p, open(editor.paths(bruto)[1], "w"), ensure_ascii=False, indent=1)
                    saida = os.path.join(tmp, f"{modo}_{k + 1}.mp4")
                    editor.render(bruto, saida)
                    editor.transcribe(saida)
                    final = _pal(json.load(open(editor.paths(saida)[0])).get("palavras"))
                    duracao = editor.duration(saida)
                res["versoes"].append({"rotulo": rot or "única", "trechos": [[round(t["s"], 2), round(t["e"], 2)] for t in trechos],
                                       "duracao": duracao, "palavras_final": final,
                                       "problemas": _conferir(trechos, pb, final),
                                       "fora": _fora(trechos, frases, pb)})
            res["versoes_iguais"] = iguais
            out["modos"][modo] = res
    return out


@app.function(secrets=M.segredos, timeout=300)
def salvar(nome: str, dado: dict):
    M._db().table("_tmp_diag").upsert({"nome": nome, "dado": json.loads(json.dumps(dado, default=float))}).execute()


@app.local_entrypoint()
def main(origem: str, modos: str = "on3,off3,off0", sem_video: bool = False):
    r = ensaio.remote(origem, [x.strip() for x in modos.split(",") if x.strip()], sem_video)
    salvar.remote(f"envio-{origem}", r)
    print(f"\n######## {r['titulo']}")
    for modo, res in r["modos"].items():
        print(f"\n=== modo {modo}: {len(res['versoes'])} versões; ganchos {len(res['ganchos'])}, CTAs {len(res['ctas'])}; "
              f"versões iguais: {res['versoes_iguais'] or 'nenhuma'}")
        for x in res["versoes"]:
            print(f"--- {x['rotulo']} ({x['duracao']:.1f}s) problemas: {x['problemas'] or 'nenhum'}")
            print("    frases do bruto fora do vídeo: " + (" | ".join(x["fora"]) or "nenhuma"))
            print("    " + " ".join(w[0] for w in x["palavras_final"]))
    print(f"\nguardado em _tmp_diag: envio-{origem}")
