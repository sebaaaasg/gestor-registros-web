"""Ventana unica del gestor: Crear, Actualizar, Partner, Desactivar, Lectura y Checklist.

La pantalla es gestor.html (pywebview) y llama a los metodos de App.
Cada tarea corre aparte como 'python portal_web.py <comando>'.
"""
import csv
import ctypes
import functools
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path

from portal_web import (
    CODIGO_CANCELADO,
    COLUMNAS,
    ENTRADA_STATEMENT,
    FORMATO_ACTUALIZAR,
    FORMATO_STATEMENT,
    PREDETERMINADOS,
    TIPOS_BUSQUEDA,
    archivo_entrada,
    fila_desactivar,
    fila_statement,
    fila_update,
    leer_tags,
    lleva_pozos,
    valores_unicos,
)

BASE = Path(__file__).resolve().parent
PORTAL = BASE / "portal_web.py"
PAGINA = BASE / "gestor.html"
ESPERA = "[ESPERA]"  # prefijo de portal_web.esperar_al_usuario

LLENAR = "Se llenarán {} registro(s) SIN guardar. Revisa cada uno y pulsa Continuar."
ESCRITURA = {  # comando de portal_web.py -> textos y formato de su lista
    "crear": {
        "titulo": "Crear tareas con Statement",
        "ayuda": "La descripción se llena como «BTS - ITEM CATEGORY». El Partner puede ir vacío.",
        "entrada": BASE / "crear_statement.txt", "formato": FORMATO_STATEMENT, "leer": fila_statement,
        "etiquetas": {"no": "Llenar sin guardar", "uno": "Crear solo uno", "todos": "Crear toda la lista"},
        "preguntas": {
            "no": LLENAR,
            "uno": "Se creará EL PRIMERO de la lista en el portal. No se puede deshacer desde aquí.",
            "todos": "Se crearán {} registros en el portal. No se puede deshacer desde aquí."},
    },
    "actualizar": {
        "titulo": "Actualizar Statement + BTS",
        "ayuda": "Entra al update por el ID, cambia el Statement Number, pone la BTS y guarda.",
        "entrada": ENTRADA_STATEMENT, "formato": FORMATO_ACTUALIZAR, "leer": fila_update,
        "etiquetas": {"no": "Llenar sin guardar", "uno": "Guardar solo uno", "todos": "Guardar toda la lista"},
        "preguntas": {
            "no": LLENAR,
            "uno": "Se guardará EL PRIMERO de la lista. No se puede deshacer desde aquí.",
            "todos": "Se guardarán {} registros. No se puede deshacer desde aquí."},
    },
    "desactivar": {
        "titulo": "Desactivar registros",
        "ayuda": "Busca el registro por el Statement, pone la BTS, Description «NO LLENAR», desmarca Status y guarda.",
        "entrada": BASE / "desactivar.txt", "formato": "Statement;BTS", "leer": fila_desactivar,
        "etiquetas": {"no": "Llenar sin guardar", "uno": "Desactivar solo uno", "todos": "Desactivar toda la lista"},
        "preguntas": {
            "no": LLENAR,
            "uno": "Se desactivará EL PRIMERO de la lista. No se puede deshacer desde aquí.",
            "todos": "Se desactivarán {} registros. No se puede deshacer desde aquí."},
    },
}
ESCRITURA["partner"] = {
    **ESCRITURA["actualizar"],
    "titulo": "Actualizar Partner",
    "ayuda": "Entra al update por el ID, cambia el Partner, vuelve a poner la BTS y guarda.",
    "entrada": BASE / "actualizar_partner.txt", "formato": "BTS;ID;Partner",
}
COLUMNAS_RESUMEN = ("Statement number", "ID", "Tag", "Imagenes cargadas", "Imagenes esperadas", "Imagenes faltantes",
                    "Imagenes aprobadas", "Imagenes pendientes", "Imagenes rechazadas")
COMANDOS_CHECKLIST = {"statement": "checklist", "bts": "checklist-bts"}


class Aviso(Exception):
    """Mensaje para el usuario: (título, texto)."""


def lineas_unicas(texto):
    return [linea for linea in valores_unicos(texto) if not linea.startswith("#")]


def leer_txt(ruta):
    """Texto del archivo; vacío si no existe."""
    return ruta.read_text(encoding="utf-8-sig") if ruta.exists() else ""


def reemplazar(ruta, texto):
    """Escribe en un temporal y lo cambia de una vez: un corte no deja el archivo a medias."""
    temporal = ruta.with_suffix(".tmp")
    temporal.write_text(texto, encoding="utf-8")
    os.replace(temporal, ruta)


def ultima_consulta(carpeta_actual, destino):
    """(tipo, archivo de entrada) de la última consulta: la de esta ventana o, si no, la
    consulta_* más reciente de destino que tenga su lista; None si no hay ninguna."""
    candidatas = [carpeta_actual] if carpeta_actual else []
    try:
        candidatas += sorted((c for c in Path(destino).glob("consulta_*") if c.is_dir()),
                             key=lambda c: c.name, reverse=True)
    except OSError:
        pass
    for carpeta in candidatas:
        for tipo in TIPOS_BUSQUEDA:
            entrada = carpeta / archivo_entrada(tipo).name
            if entrada.is_file():
                return tipo, entrada
    return None


# ==========================================
# TAREAS (una por pantalla)
# ==========================================

class Tarea:
    """Un proceso de portal_web.py y lo que se muestra de él. App.candado protege todo."""

    marcas_error = ("[ERROR]", "Traceback")

    def __init__(self, candado):
        self.candado = candado
        self.proceso = None
        self.estado = "Listo. El CAPTCHA se resuelve en el navegador que se abre."
        self.tono = "listo"  # listo, trabajando, espera, cancelando, bien, mal o cancelado
        self.errores = False
        self.corrida = 0  # cambia al arrancar: la página vacía su registro
        self.log = []
        self.filas = []
        self.carpeta = None
        self.inicio = self.segundos = None

    def escribir(self, texto):
        self.log.append(texto)

    def lanzar(self, argumentos, estado):
        ejecutable = Path(sys.executable)
        if ejecutable.name.lower() == "pythonw.exe":
            ejecutable = ejecutable.with_name("python.exe")
        try:
            self.proceso = subprocess.Popen(
                [str(ejecutable), "-u", str(PORTAL), *argumentos],
                cwd=BASE, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace",
                env={**os.environ, "PYTHONIOENCODING": "utf-8"},
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
        except OSError as error:
            raise Aviso("No se pudo iniciar", str(error)) from None
        self.corrida += 1
        self.log, self.filas, self.errores = [], [], False
        self.estado, self.tono = estado, "trabajando"
        self.inicio, self.segundos = time.monotonic(), 0
        threading.Thread(target=self.leer, args=(self.proceso,), daemon=True).start()

    def leer(self, proceso):
        """Hilo propio: pasa la salida del proceso al registro hasta que termina."""
        try:
            for linea in proceso.stdout:
                with self.candado:
                    self.recibir(linea)
        finally:
            proceso.stdout.close()
            codigo = proceso.wait()
            with self.candado:
                try:
                    proceso.stdin.close()
                except OSError:
                    pass
                self.segundos = int(time.monotonic() - self.inicio)
                try:
                    self.tono, self.estado = self.terminar(codigo)
                finally:
                    self.proceso = None

    def recibir(self, linea):
        self.escribir(linea)
        if self.es_error(linea):
            self.errores = True
        if ESPERA in linea and not self.proceso.stdin.closed:
            mensaje = linea.replace(ESPERA, "").strip()
            if "Inicia sesion y resuelve" in mensaje:
                mensaje = "Inicia sesión y resuelve el CAPTCHA en el navegador. Luego pulsa Continuar."
            self.estado, self.tono = mensaje, "espera"

    def es_error(self, linea):
        return any(marca in linea for marca in self.marcas_error)

    def continuar(self):
        if self.tono != "espera":
            return
        try:
            self.proceso.stdin.write("\n")
            self.proceso.stdin.flush()
        except (OSError, ValueError) as error:
            raise Aviso("No se pudo continuar", str(error)) from None
        self.inicio = time.monotonic()  # no contar lo que tomó el CAPTCHA
        self.estado, self.tono = "Continuando…", "trabajando"

    def cancelar(self):
        """Cierra stdin: portal_web.py lo nota en el siguiente punto seguro, cierra el
        navegador y termina. No se mata el proceso: podría estar a mitad de un guardado."""
        if self.proceso is None:
            return
        self.estado, self.tono = "Cancelando… se termina el paso en curso y se cierra el navegador.", "cancelando"
        try:
            self.proceso.stdin.close()
        except OSError:
            pass  # el proceso ya había terminado

    def cargar_csv(self, nombre, columnas):
        """Lee el CSV del scraper a self.filas; si falla a la mitad, conserva lo leído."""
        ruta = self.carpeta / nombre
        try:
            if ruta.exists():
                with ruta.open(encoding="utf-8-sig", newline="") as archivo:
                    for fila in csv.DictReader(archivo, delimiter=";"):
                        self.filas.append([fila.get(c) or "" for c in columnas])
        except (OSError, csv.Error, UnicodeError) as error:
            self.errores = True
            self.escribir(f"No se pudo leer {nombre}: {error}\n")
        return len(self.filas)

    def ver(self, corrida, desde):
        """Lo que la página muestra; del registro, solo lo que todavía no tiene."""
        if self.proceso is not None and self.tono != "espera":
            self.segundos = int(time.monotonic() - self.inicio)
        return {"estado": self.estado, "tono": self.tono, "ocupada": self.proceso is not None,
                "segundos": self.segundos, "corrida": self.corrida, "escritos": len(self.log),
                "log": "".join(self.log[desde if corrida == self.corrida else 0:]), "filas": len(self.filas)}


class Escritura(Tarea):
    """Crear, Actualizar, Partner y Desactivar: llenan formularios del portal."""

    def __init__(self, candado, comando):
        super().__init__(candado)
        self.comando = comando
        self.textos = ESCRITURA[comando]
        self.entrada = self.textos["entrada"]
        self.guardar = "no"

    def iniciar(self, pedido):
        """Sin 'confirmado' devuelve la pregunta; con él, arranca."""
        guardar = pedido["guardar"]
        pregunta = self.textos["preguntas"][guardar]
        filas = lineas_unicas(pedido["texto"])
        malas = [f for f in filas if self.textos["leer"](f) is None]
        if not filas or malas:
            raise Aviso("Datos incompletos", f"Cada línea tiene que ser «{self.textos['formato']}»."
                        + (f"\n\nRevisa: {malas[0]}" if malas else ""))
        extra, aviso = self.pozos(filas, pedido.get("pozos"))
        if not pedido.get("confirmado"):
            return {"pregunta": pregunta.format(len(filas)) + aviso}
        try:
            self.entrada.write_text("\n".join(filas), encoding="utf-8")
        except OSError as error:
            raise Aviso("No se pudo guardar la lista", str(error)) from None
        self.guardar = guardar
        self.lanzar([self.comando, "--entrada", str(self.entrada), "--guardar", guardar, *extra],
                    f"Procesando {len(filas)} registro(s)…")

    @staticmethod
    def categorias(filas):
        """[(Item Category, lleva Pozos Num por defecto)] de la lista, sin repetir."""
        leidas = map(fila_statement, filas)
        return [(c, lleva_pozos(c)) for c in dict.fromkeys(f["Item Category"] for f in leidas if f)]

    def pozos(self, filas, pozos):
        """(argumentos extra, texto para la confirmación). pozos: None o {numero, categorias};
        categorias None = no se eligió nada y vale la opción por defecto."""
        if self.comando != "crear" or not pozos:
            return [], ""
        numero = str(pozos["numero"]).strip()
        if not numero.isdecimal() or int(numero) < 1:
            raise Aviso("Pozos Num", "Indica un número entero desde 1.")
        elegidas = [c for c, defecto in self.categorias(filas)
                    if (defecto if pozos["categorias"] is None else c in pozos["categorias"])]
        if not elegidas:
            raise Aviso("Pozos Num", "Ninguna Item Category de la lista está marcada. Pulsa «Elegir categorías…».")
        return (["--pozos", str(int(numero)), *(f"--pozos-categoria={c}" for c in elegidas)],
                f"\n\nPozos Num = {int(numero)} solo en:\n- " + "\n- ".join(elegidas))

    def terminar(self, codigo):
        if codigo == CODIGO_CANCELADO:
            return "cancelado", "Cancelado. No se deshace lo que ya se guardó: revisa Actividad."
        if codigo != 0 or self.errores:
            return "mal", "Terminó con errores. Revisa Actividad."
        if self.guardar == "no":
            return "bien", "Formularios llenados. No se guardó nada."
        return "bien", "Terminado. Revisa Actividad."


class Lectura(Tarea):
    """Consulta registros y conteos de fotos; cada consulta deja su carpeta consulta_*."""

    def es_error(self, linea):
        return linea.startswith("Error ")

    @staticmethod
    def destino(pedido):
        if not pedido["destino"].strip():
            raise Aviso("Datos incompletos", "Indica una carpeta de destino.")
        return pedido["destino"].strip()

    def iniciar(self, pedido):
        tipo, valores, destino = pedido["tipo"], valores_unicos(pedido["texto"]), self.destino(pedido)
        if not valores:
            raise Aviso("Datos incompletos", f"Ingresa al menos un {TIPOS_BUSQUEDA[tipo][2]}.")
        self.consultar(tipo, valores, destino, pedido["omitir"])

    def refrescar(self, pedido):
        """Repite la última consulta, sin mirar la lista de la pantalla."""
        destino = self.destino(pedido)
        previa = ultima_consulta(self.carpeta, destino)
        if previa is None:
            raise Aviso("Sin consulta previa", "Todavía no hay ninguna consulta en la carpeta de destino.")
        tipo, archivo = previa
        try:
            valores = valores_unicos(leer_txt(archivo))
        except (OSError, UnicodeError) as error:
            raise Aviso("No se pudo leer la última consulta", str(error)) from None
        if not valores:
            raise Aviso("Sin valores", f"La última consulta ({archivo.parent.name}) no tiene valores.")
        self.consultar(tipo, valores, destino, pedido["omitir"], origen=archivo.parent.name)

    def consultar(self, tipo, valores, destino, omitir, origen=None):
        omitir = [palabra.strip() for palabra in omitir.split(",") if palabra.strip()]
        try:
            carpeta = Path(destino).expanduser().resolve() / datetime.now().strftime("consulta_%Y%m%d_%H%M%S_%f")
            carpeta.mkdir(parents=True)
            entrada = carpeta / archivo_entrada(tipo).name
            entrada.write_text("\n".join(valores), encoding="utf-8")
        except OSError as error:
            raise Aviso("No se pudo iniciar", str(error)) from None
        cuantos = f"{len(valores)} {'BTS' if tipo == 'bts' else 'statements'}"
        self.lanzar(["lectura", "--tipo", tipo, "--entrada", str(entrada), "--salida", str(carpeta),
                     "--perfil", str(BASE / "perfil_navegador"), *(["--omitir", *omitir] if omitir else [])],
                    f"Actualizando lectura de {cuantos} ({origen}) desde el portal…" if origen
                    else f"Consultando {cuantos}…")
        self.carpeta = carpeta

    def terminar(self, codigo):
        cantidad = self.cargar_csv("registros.csv", COLUMNAS)
        if codigo == CODIGO_CANCELADO:
            return "cancelado", f"Consulta cancelada: {cantidad} registros guardados hasta ese momento."
        if codigo != 0:
            return "mal", "La consulta falló. Revisa Actividad; los CSV disponibles conservan el progreso guardado."
        if self.errores:
            return "mal", f"Finalizado con errores: {cantidad} registros guardados. Revisa Actividad."
        return "bien", f"Consulta finalizada: {cantidad} registros guardados."


class Checklist(Tarea):
    """Consulta imágenes por statement o BTS. No guarda resultados: el scraper escribe en una
    carpeta temporal que se borra al cargar el resumen."""

    marcas_error = ("Error ID ", "Error Statement ")

    def iniciar(self, pedido):
        valores = valores_unicos(pedido["texto"])
        if not valores:
            raise Aviso("Datos incompletos", "Ingresa al menos un valor a buscar.")
        self.guardar_lista("omisiones", pedido["omisiones"])
        self.guardar_lista("tags", pedido["tags"])
        carpeta = None
        try:
            carpeta = Path(tempfile.mkdtemp(prefix="checklist_"))
            listas = {"statements.txt": "\n".join(valores), "categorias_tags.txt": pedido["tags"].strip(),
                      "items_omitidos.txt": "\n".join(valores_unicos(pedido["omisiones"]))}
            for nombre, texto in listas.items():
                (carpeta / nombre).write_text(texto, encoding="utf-8")
            self.lanzar([COMANDOS_CHECKLIST[pedido["tipo"]], "--entrada", str(carpeta / "statements.txt"),
                         "--salida", str(carpeta), "--perfil", str(BASE / "perfil_navegador"),
                         "--omitir-items", str(carpeta / "items_omitidos.txt"),
                         "--tags", str(carpeta / "categorias_tags.txt")],
                        f"Consultando {len(valores)} {'BTS' if pedido['tipo'] == 'bts' else 'statements'}…")
        except (OSError, Aviso) as error:
            if carpeta:
                shutil.rmtree(carpeta, ignore_errors=True)
            raise error if isinstance(error, Aviso) else Aviso("No se pudo iniciar", str(error)) from None
        self.carpeta = carpeta

    def guardar_lista(self, cual, texto):
        """Guarda los ítems a omitir o los tags; devuelve el mensaje para el estado."""
        try:
            if cual == "tags":
                cuantos = len(leer_tags(texto))
                reemplazar(BASE / "categorias_tags.txt", texto.strip())
                return f"Tags guardados: {cuantos} categorías para la siguiente consulta."
            textos = valores_unicos(texto)
            reemplazar(BASE / "items_omitidos.txt", "\n".join(textos))
            return f"Lista guardada: {len(textos)} textos a omitir en la siguiente consulta."
        except (OSError, ValueError) as error:
            raise Aviso("No se pudieron guardar los tags" if cual == "tags" else "No se pudo guardar la lista",
                        str(error)) from None

    def terminar(self, codigo):
        cantidad = self.cargar_csv("resumen.csv", COLUMNAS_RESUMEN)
        shutil.rmtree(self.carpeta, ignore_errors=True)
        self.carpeta = None
        if codigo == CODIGO_CANCELADO:
            return "cancelado", f"Consulta cancelada: {cantidad} registros en Resumen leídos hasta ese momento."
        if codigo != 0:
            return "mal", f"La consulta falló. Revisa Actividad; Resumen muestra {cantidad} registros leídos hasta el fallo."
        if self.errores:
            return "mal", f"Finalizado con errores: {cantidad} registros en Resumen. Revisa Actividad."
        return "bien", f"Consulta finalizada: {cantidad} registros en Resumen."


# ==========================================
# LO QUE LLAMA LA PÁGINA
# ==========================================

def accion(metodo):
    """La página recibe los Aviso como {"aviso": [título, texto]} y los muestra."""
    @functools.wraps(metodo)
    def envuelta(*args):
        try:
            return metodo(*args)
        except Aviso as aviso:
            return {"aviso": aviso.args}
    return envuelta


class App:
    def __init__(self):
        self.candado = threading.RLock()  # cada llamada de la página llega en su propio hilo
        self.tareas = {**{c: Escritura(self.candado, c) for c in ESCRITURA},
                       "lectura": Lectura(self.candado), "checklist": Checklist(self.candado)}
        self.ventana = None
        self.aviso_cierre = False

    def funciones(self):
        return (self.inicial, self.ver, self.iniciar, self.refrescar, self.continuar, self.cancelar, self.resultados,
                self.categorias, self.guardar_lista, self.importar, self.elegir_carpeta, self.abrir_resultados)

    def inicial(self):
        """Textos y listas guardadas con los que arranca la página."""
        def cargar(clave, ruta, defecto=""):
            try:
                return leer_txt(ruta) if ruta.exists() else defecto
            except (OSError, UnicodeError) as error:
                self.tareas[clave].escribir(f"No se pudo cargar {ruta.name}: {error}\n")
                return ""

        with self.candado:
            return {
                "escritura": {c: {**{k: ESCRITURA[c][k] for k in ("titulo", "ayuda", "formato", "etiquetas")},
                                  "texto": cargar(c, self.tareas[c].entrada)} for c in ESCRITURA},
                "tipos": {tipo: datos[2] for tipo, datos in TIPOS_BUSQUEDA.items()},
                "lectura": {"textos": {tipo: cargar("lectura", archivo_entrada(tipo)) for tipo in TIPOS_BUSQUEDA},
                            "destino": str(BASE / "resultados"), "columnas": COLUMNAS},
                "checklist": {"texto": cargar("checklist", BASE / "checklist_entrada.txt"),
                              "omisiones": cargar("checklist", BASE / "items_omitidos.txt"),
                              "tags": cargar("checklist", BASE / "categorias_tags.txt", PREDETERMINADOS),
                              "columnas": COLUMNAS_RESUMEN},
            }

    def ver(self, vistos):
        """vistos: tarea -> [corrida, líneas que ya tiene la página]."""
        with self.candado:
            aviso, self.aviso_cierre = self.aviso_cierre, False
            return {"cierre": aviso, "tareas": {c: t.ver(*vistos.get(c, (0, 0))) for c, t in self.tareas.items()}}

    def exigir_sesion_libre(self):
        """Chromium no abre dos veces el mismo perfil."""
        if any(t.proceso is not None for t in self.tareas.values()):
            raise Aviso("Sesión en uso", "Otra tarea está trabajando y todas comparten la misma sesión. "
                        "Espera a que termine o cancélala.")

    @accion
    def iniciar(self, clave, pedido):
        with self.candado:
            self.exigir_sesion_libre()
            return self.tareas[clave].iniciar(pedido)

    @accion
    def refrescar(self, pedido):
        with self.candado:
            self.exigir_sesion_libre()
            return self.tareas["lectura"].refrescar(pedido)

    @accion
    def continuar(self, clave):
        with self.candado:
            self.tareas[clave].continuar()

    def cancelar(self, clave):
        with self.candado:
            self.tareas[clave].cancelar()

    def resultados(self, clave):
        with self.candado:
            return list(self.tareas[clave].filas)

    def categorias(self, texto):
        return Escritura.categorias(lineas_unicas(texto))

    @accion
    def guardar_lista(self, cual, texto):
        with self.candado:
            tarea = self.tareas["checklist"]
            if tarea.proceso is not None:
                raise Aviso("Consulta en curso", "Espera a que termine para guardar la lista.")
            tarea.estado, tarea.tono = tarea.guardar_lista(cual, texto), "bien"

    @accion
    def importar(self):
        import webview
        rutas = self.ventana.create_file_dialog(webview.FileDialog.OPEN, file_types=("Texto (*.txt)",))
        if not rutas:
            return None
        try:
            return {"texto": leer_txt(Path(rutas[0]))}
        except (OSError, UnicodeError) as error:
            raise Aviso("No se pudo importar", str(error)) from None

    def elegir_carpeta(self):
        import webview
        rutas = self.ventana.create_file_dialog(webview.FileDialog.FOLDER)
        return rutas[0] if rutas else None

    @accion
    def abrir_resultados(self, destino=None):
        """Lectura: su última consulta o la carpeta de destino. Las demás: resultados/."""
        ruta = BASE / "resultados" if destino is None else self.tareas["lectura"].carpeta or destino
        try:
            os.startfile(str(ruta))
        except OSError as error:
            raise Aviso("No se pudo abrir la carpeta", str(error)) from None

    def al_cerrar(self):
        """False impide cerrar con una tarea en curso; la página muestra el aviso en su siguiente ver()."""
        # Sin candado: corre en el hilo de la ventana, que no debe esperar a nadie
        if any(t.proceso is not None for t in self.tareas.values()):
            self.aviso_cierre = True
            return False
        return True


def abrir_ventana():
    import webview  # aquí para que las pruebas no lo necesiten
    app = App()
    pantalla = webview.screens[0]
    app.ventana = webview.create_window(
        "Gestor de registros", html=PAGINA.read_text(encoding="utf-8"),
        width=min(1180, int(pantalla.width * 0.92)), height=min(840, int(pantalla.height * 0.88)),
        min_size=(860, 600), text_select=True, zoomable=True)
    app.ventana.expose(*app.funciones())
    app.ventana.events.closing += app.al_cerrar
    webview.start(gui="edgechromium")


def main():
    try:
        abrir_ventana()
    except Exception as error:  # noqa: BLE001 - con pythonw no se vería nada
        ayuda = "\n\nInstálalo con: python -m pip install -r requirements.txt" if isinstance(error, ImportError) else ""
        ctypes.windll.user32.MessageBoxW(None, f"No se pudo abrir la ventana: {error}{ayuda}", "Gestor de registros", 0x10)


if __name__ == "__main__":
    main()
