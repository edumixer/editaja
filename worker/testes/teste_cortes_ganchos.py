"""Os testes agora ficam junto do pacote que vai para o Modal: worker/nuvem/editaja-nuvem/testes/.
Este arquivo só roda todos eles (python worker/testes/teste_cortes_ganchos.py)."""
import pathlib, runpy, sys
alvo = pathlib.Path(__file__).resolve().parent.parent / "nuvem" / "editaja-nuvem" / "testes" / "rodar_todos.py"
sys.argv = [str(alvo)]
runpy.run_path(str(alvo), run_name="__main__")
