"""Cancelar = cerrar stdin. Ejecutar: python test_cancelar.py (no abre navegador ni usa el portal)."""
import subprocess
import sys
from pathlib import Path

from portal_web import CODIGO_CANCELADO

PASOS = """
import sys, time, portal_web as b
print("listo", flush=True)
try:
    {cuerpo}
except b.Cancelado:
    sys.exit(b.CODIGO_CANCELADO)
"""
TRABAJANDO = "[(b.revisar_cancelacion(), time.sleep(0.05)) for _ in range(100)]"
ESPERANDO = "b.esperar_al_usuario('captcha')"


def correr(cuerpo, cancela, **opciones):
    proceso = subprocess.Popen([sys.executable, "-u", "-c", PASOS.format(cuerpo=cuerpo)],
                               cwd=Path(__file__).parent, stdout=subprocess.PIPE,
                               **{"stdin": subprocess.PIPE, **opciones})
    proceso.stdout.readline()
    if cancela:
        proceso.stdin.close()
    codigo = proceso.wait(30)
    proceso.stdout.close()
    return codigo


if __name__ == "__main__":
    assert correr(TRABAJANDO, cancela=True) == CODIGO_CANCELADO
    assert correr(ESPERANDO, cancela=True) == CODIGO_CANCELADO
    assert correr(TRABAJANDO, cancela=False) == 0  # stdin abierto: no se cancela solo
    assert correr(ESPERANDO, cancela=False, stdin=subprocess.DEVNULL) == 0  # sin consola, como antes
    print("OK")
