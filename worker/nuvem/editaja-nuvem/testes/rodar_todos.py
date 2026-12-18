"""Roda TODOS os testes do editor. Use antes de qualquer deploy (o publicar.bat já faz isso sozinho).
    python testes/rodar_todos.py
Sai com erro (e o publicar.bat não publica) se qualquer teste falhar."""
import os as _os, sys as _sys
if not _sys.flags.utf8_mode:          # Windows: força UTF-8 (acentos da transcrição e do plano)
    import subprocess as _sp
    raise SystemExit(_sp.call([_sys.executable, "-X", "utf8"] + _sys.argv))

import pathlib, subprocess, sys

AQUI = pathlib.Path(__file__).resolve().parent
TESTES = ["teste_cortes_ganchos.py", "teste_recomecos.py", "teste_versoes.py", "teste_regras_fixas.py"]
falhou = []
for t in TESTES:
    print(f"\n===== {t}")
    r = subprocess.run([sys.executable, "-X", "utf8", str(AQUI / t)], cwd=str(AQUI.parent))
    if r.returncode:
        falhou.append(t)
print("\n" + ("TODOS OS TESTES PASSARAM" if not falhou else "FALHARAM: " + ", ".join(falhou) + "  -> NÃO publique"))
sys.exit(1 if falhou else 0)
