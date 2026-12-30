"""Tareas de la ventana. Ejecutar: python test_gestor.py (portal simulado: no abre navegador ni ventana)."""
import asyncio
import csv
import json
import subprocess
import sys
import tempfile
import time
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import gestor
import portal_web
from portal_web import COLUMNAS

PORTAL_SIMULADO = """
import json, sys, time
sys.path.insert(0, {base!r})
import portal_web as b
from pathlib import Path
a = sys.argv[1:]
print(json.dumps(a), flush=True)
entrada = Path(a[a.index("--entrada") + 1]).read_text(encoding="utf-8")
try:
    b.esperar_al_usuario("Inicia sesion y resuelve el CAPTCHA; cuando termines, presiona ENTER.")
    if "LENTO" in entrada:
        for _ in range(400):
            b.revisar_cancelacion(); time.sleep(0.05)
    if "FALLA" in entrada:
        print("[ERROR] algo"); print("Error ID 5"); print("Error x")
    if "--salida" in a:
        nombre, columnas = (("registros.csv", b.COLUMNAS) if a[0] == "lectura" else ("resumen.csv", {resumen!r}))
        filas = [";".join(columnas)] + [";".join(str(i % 3 if c.startswith(("Imagenes", "Items")) else f"{{c[:4]}} {{i}}") for c in columnas) for i in range({filas})]
        (Path(a[a.index("--salida") + 1]) / nombre).write_text("\\n".join(filas), encoding="utf-8-sig")
except b.Cancelado:
    sys.exit(b.CODIGO_CANCELADO)
"""


def preparar(carpeta, filas=3):
    """App que lanza un portal simulado y solo escribe dentro de carpeta."""
    base = gestor.BASE
    gestor.PORTAL = carpeta / "portal_simulado.py"
    gestor.PORTAL.write_text(PORTAL_SIMULADO.format(base=str(base), resumen=gestor.COLUMNAS_RESUMEN, filas=filas),
                                encoding="utf-8")
    gestor.BASE = carpeta
    gestor.archivo_entrada = lambda tipo: carpeta / ("bts.txt" if tipo == "bts" else "statements.txt")
    for comando, textos in gestor.ESCRITURA.items():
        textos["entrada"] = carpeta / f"{comando}.txt"
    return gestor.App()


def hasta(app, clave, tono):
    limite = time.monotonic() + 20
    while True:
        t = app.ver({})["tareas"][clave]
        if t["tono"] == tono and (tono in ("espera", "trabajando") or not t["ocupada"]):
            return t
        assert time.monotonic() < limite, t
        time.sleep(0.02)


def correr(app, clave, pedido, tono="bien"):
    assert app.iniciar(clave, pedido) is None
    t = hasta(app, clave, "espera")
    assert t["estado"].endswith("Luego pulsa Continuar.")
    app.continuar(clave)
    t = hasta(app, clave, tono)
    return t, json.loads(t["log"].splitlines()[0])


def probar(carpeta):
    app = preparar(carpeta)
    assert "LISTA" not in app.inicial()["escritura"]["crear"]["texto"]

    # Crear: valida, pregunta y recién entonces escribe la lista y arranca
    lista = "# nota\nS1;P;B1;POZO DEMO\nS2;;B2;TABLERO\nS1;P;B1;POZO DEMO"
    pedido = {"guardar": "todos", "texto": lista, "pozos": None}
    assert app.iniciar("crear", {**pedido, "texto": "S1;P"})["aviso"][0] == "Datos incompletos"
    assert app.iniciar("crear", {**pedido, "texto": "# nada"})["aviso"][0] == "Datos incompletos"
    assert "Se crearán 2 registros" in app.iniciar("crear", pedido)["pregunta"]
    assert not (carpeta / "crear.txt").exists() and app.tareas["crear"].proceso is None
    t, args = correr(app, "crear", {**pedido, "confirmado": True})
    assert args == ["crear", "--entrada", str(carpeta / "crear.txt"), "--guardar", "todos"]
    assert (carpeta / "crear.txt").read_text(encoding="utf-8") == "S1;P;B1;POZO DEMO\nS2;;B2;TABLERO"
    assert t["estado"].startswith("Terminado")

    # Pozos Num: por defecto POZO DEMO; lo elegido a mano manda; un número malo no arranca
    def pozos(numero, categorias):
        return app.iniciar("crear", {**pedido, "pozos": {"numero": numero, "categorias": categorias}})
    assert pozos("2", None)["pregunta"].endswith("Pozos Num = 2 solo en:\n- POZO DEMO")
    assert pozos("2", ["TABLERO"])["pregunta"].endswith("solo en:\n- TABLERO")
    for malo in (("0", None), ("x", None), ("", None), ("2", []), ("2", ["OTRA"])):
        assert pozos(*malo)["aviso"][0] == "Pozos Num", malo
    _, args = correr(app, "crear", {**pedido, "confirmado": True, "pozos": {"numero": "2", "categorias": None}})
    assert args[-3:] == ["--pozos", "2", "--pozos-categoria=POZO DEMO"]
    assert app.categorias(lista) == [("POZO DEMO", True), ("TABLERO", False)]

    # Los otros comandos, cada uno con su lista y su formato
    for comando, texto in (("actualizar", "B1;12;S1"), ("partner", "B1;12;P"), ("desactivar", "S1;B1")):
        t, args = correr(app, comando, {"guardar": "no", "texto": texto, "confirmado": True})
        assert args == [comando, "--entrada", str(carpeta / f"{comando}.txt"), "--guardar", "no"]
        assert t["estado"] == "Formularios llenados. No se guardó nada."
    correr(app, "partner", {"guardar": "uno", "texto": "FALLA;12;P", "confirmado": True}, "mal")

    # Una sola tarea a la vez, no se cierra a mitad y Cancelar termina el proceso
    destino = carpeta / "resultados"
    lectura = {"tipo": "bts", "texto": "LENTO\nB2\nB2", "destino": str(destino), "omitir": ""}
    assert app.al_cerrar() is True
    assert app.iniciar("lectura", lectura) is None
    hasta(app, "lectura", "espera")
    assert app.iniciar("crear", {**pedido, "confirmado": True})["aviso"][0] == "Sesión en uso"
    assert app.refrescar(lectura)["aviso"][0] == "Sesión en uso"
    assert app.al_cerrar() is False and app.ver({})["cierre"] is True and app.ver({})["cierre"] is False
    app.continuar("lectura")
    hasta(app, "lectura", "trabajando")
    app.cancelar("lectura")
    assert "cancelada" in hasta(app, "lectura", "cancelado")["estado"]
    assert app.iniciar("lectura", lectura) is None  # cancelar durante la espera
    hasta(app, "lectura", "espera")
    app.cancelar("lectura")
    hasta(app, "lectura", "cancelado")

    # Lectura: argumentos, resultados y solo el registro nuevo
    t, args = correr(app, "lectura", {**lectura, "tipo": "statement", "texto": "S1", "omitir": " a, ,b "})
    ultima = app.tareas["lectura"].carpeta
    assert args == ["lectura", "--tipo", "statement", "--entrada", str(ultima / "statements.txt"), "--salida", str(ultima),
                    "--perfil", str(carpeta / "perfil_navegador"), "--omitir", "a", "b"]
    assert t["filas"] == 3 and len(app.resultados("lectura")[0]) == len(COLUMNAS)
    assert app.ver({"lectura": [t["corrida"], t["escritos"]]})["tareas"]["lectura"]["log"] == ""
    assert app.ver({"lectura": [t["corrida"] - 1, 99]})["tareas"]["lectura"]["log"] == t["log"]
    assert app.iniciar("lectura", {**lectura, "texto": " "})["aviso"][0] == "Datos incompletos"
    assert app.iniciar("lectura", {**lectura, "destino": " "})["aviso"][0] == "Datos incompletos"
    # Actualizar lectura: repite la última consulta, aunque la página diga otro tipo
    assert app.refrescar({"destino": str(destino), "omitir": ""}) is None
    hasta(app, "lectura", "espera")
    app.continuar("lectura")
    args = json.loads(hasta(app, "lectura", "bien")["log"].splitlines()[0])
    assert args[2] == "statement" and args[-1] == str(carpeta / "perfil_navegador")
    app.tareas["lectura"].carpeta = None
    assert app.refrescar({"destino": str(carpeta / "vacia"), "omitir": ""})["aviso"][0] == "Sin consulta previa"

    # Checklist: guarda sus listas y borra la carpeta temporal
    checklist = {"tipo": "bts", "texto": "B1", "omisiones": "foto\nfoto\n", "tags": "RADIO=RAD"}
    assert app.iniciar("checklist", {**checklist, "tags": "RADIO"})["aviso"][0] == "No se pudieron guardar los tags"
    t, args = correr(app, "checklist", checklist)
    temporal = Path(args[args.index("--salida") + 1])
    assert args[0] == "checklist-bts" and t["filas"] == 3 and not temporal.exists()
    assert (carpeta / "items_omitidos.txt").read_text(encoding="utf-8") == "foto"
    correr(app, "checklist", {**checklist, "tipo": "statement", "texto": "FALLA"}, "mal")
    app.guardar_lista("tags", "A=B\nC=D")
    assert app.ver({})["tareas"]["checklist"]["estado"].startswith("Tags guardados: 2")


def probar_lectura_completa(carpeta):
    """Una consulta anterior a la que le faltan registros no recorta la siguiente."""
    portal = [{"Statement number": s, "BTS": "B1", "Item Category": "TORRE", "item": i}
              for s, i in (("S1", "1"), ("S1", "2"), (":S1", "3"))]  # el portal busca por parte del nombre
    anterior, nueva = carpeta / "consulta_1", carpeta / "consulta_2"
    anterior.mkdir()
    (anterior / "registros.csv").write_text("Statement number;BTS;Item Category;item\nS1;B1;TORRE;1", encoding="utf-8-sig")
    entrada = carpeta / "lista.txt"
    entrada.write_text("S1", encoding="utf-8")

    async def nada(*_, **__):
        pass

    async def buscar(*_):
        return portal

    async def leer(*_):
        return [{"Nombre del item": "T"}]

    async def abrir(**_):
        return SimpleNamespace(pages=[None], request=None, close=nada)

    @asynccontextmanager
    async def playwright():
        yield SimpleNamespace(chromium=SimpleNamespace(launch_persistent_context=abrir))

    with patch.multiple(portal_web, async_playwright=playwright, iniciar_sesion_lectura=nada, descargar=nada,
                        url_busqueda=lambda *_: "", obtener_todos_registros=buscar, leer_resumen_imagenes=leer), \
            patch.object(sys, "argv", ["lectura", "--entrada", str(entrada), "--salida", str(nueva)]):
        asyncio.run(portal_web.main_lectura())
    with (nueva / "registros.csv").open(encoding="utf-8-sig", newline="") as archivo:
        assert [fila["item"] for fila in csv.DictReader(archivo, delimiter=";")] == ["1", "2", "3"]


def probar_libreria_faltante():
    """Con pythonw no hay consola: si falta una librería, tiene que salir el aviso."""
    codigo = """
import ctypes, sys
sys.executable, sys.modules["scrapling"] = "pythonw.exe", None
ctypes.windll.user32.MessageBoxW = lambda *a: print(a[1])
import gestor"""
    r = subprocess.run([sys.executable, "-c", codigo], cwd=Path(__file__).parent, capture_output=True, text=True)
    assert r.returncode == 1 and "scrapling" in r.stdout and "pip install -r requirements.txt" in r.stdout, r


if __name__ == "__main__":
    probar_libreria_faltante()
    with tempfile.TemporaryDirectory() as temporal:
        probar_lectura_completa(Path(temporal))
    with tempfile.TemporaryDirectory() as temporal:
        probar(Path(temporal).resolve())
    print("OK")
