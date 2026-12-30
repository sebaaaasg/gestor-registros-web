"""Todo lo que habla con el portal web de registros.

Se usa como: python portal_web.py <comando> [opciones]
  crear, actualizar, partner, desactivar, verificar, lectura, checklist, checklist-bts
La ventana (gestor.py) importa de aqui. La direccion del portal se lee de config.json.
"""
import argparse
import asyncio
import csv
import json
import re
import sys
import unicodedata
from collections import Counter
from datetime import date
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urljoin, urlparse

try:
    from playwright.async_api import async_playwright
    from playwright.sync_api import sync_playwright
    from scrapling import Selector
except ImportError as error:
    if Path(sys.executable).name.lower() == "pythonw.exe":  # las ventanas no tienen consola: no se vería nada
        import ctypes
        ctypes.windll.user32.MessageBoxW(None, f"Falta instalar una librería: {error}\n\nInstálala con: "
                                         "python -m pip install -r requirements.txt", "Gestor de registros", 0x10)
    raise


# ======================================================================
# Categorias
# Tags de categorías compartidos por la interfaz y el scraper.
# ======================================================================

PREDETERMINADOS = "INFRAESTRUCTURA=INF\nM&E=M&E\nRADIO=RAD\nMICROONDAS=Tx Mw"


def normalizar_tag(nombre):
    return " ".join(nombre.casefold().split())


def leer_tags(texto):
    tags = {}
    for numero, linea in enumerate(texto.splitlines(), 1):
        if not linea.strip():
            continue
        nombre, separador, tag = linea.partition("=")
        nombre = normalizar_tag(nombre)
        tag = tag.strip()
        if not separador or not nombre or not tag:
            raise ValueError(f"Línea {numero}: usa Categoría=Tag, sin valores vacíos.")
        if nombre in tags:
            raise ValueError(f"Línea {numero}: categoría repetida: {nombre}.")
        tags[nombre] = tag
    return tags


def tag_categoria(categoria, tags):
    categoria = normalizar_tag(categoria)
    return next((tag for nombre, tag in tags.items() if nombre in categoria), "OTROS")


# ======================================================================
# Verificar
# Verifica si existen registros filtrando por BTS e Item Category.
# ======================================================================

AQUI = Path(__file__).resolve().parent


def leer_config():
    """Direccion y nombres propios del portal. config.json no se sube al repositorio;
    sin el, vale config.ejemplo.json, que apunta a esta misma PC."""
    ruta = AQUI / "config.json"
    if not ruta.exists():
        ruta = AQUI / "config.ejemplo.json"
    return json.loads(ruta.read_text(encoding="utf-8-sig"))


CONFIG = leer_config()
PORTAL = CONFIG["portal"].rstrip("/")
RUTA = urlparse(PORTAL).path
FORMULARIO = CONFIG["formulario"]  # prefijo de los id de los campos: registro -> #registro-name
INDEX_URL = PORTAL + "/index"
# Perfil unico para todas las pestanas: una sola sesion.
PERFIL = AQUI / "perfil_navegador"

COLUMNAS_VERIFICAR = ["BTS", "Partner", "Item Category", "Existe", "Registros", "Statements", "IDs", "URL"]

PLANTILLA_BTS = (
    "# Una BTS por linea, opcionalmente con su Partner separado por ';'\n"
    "# El Partner es informativo: va al CSV, no filtra la busqueda.\n"
    "# Ejemplo: SITIO001;PROVEEDOR EJEMPLO\n"
)
PLANTILLA_CAT = (
    "# Una Item Category por linea: nombre (sin importar tildes ni mayusculas) o su id numerico.\n"
    "# Archivo vacio = no se filtra por categoria.\n"
)


def normalizar(texto):
    texto = unicodedata.normalize("NFKD", texto)
    texto = "".join(c for c in texto if not unicodedata.combining(c))
    return " ".join(texto.casefold().split())


def leer_bts(ruta):
    """{BTS: Partner} desde lineas 'BTS' o 'BTS;Partner'. El Partner no filtra."""
    listado = {}
    for linea in leer_lineas(ruta, PLANTILLA_BTS):
        bts, _, partner = linea.partition(";")
        if bts.strip():
            listado.setdefault(bts.strip(), partner.strip())
    return listado


def leer_lineas(ruta, plantilla):
    if not ruta.exists():
        ruta.write_text(plantilla, encoding="utf-8")
        return []
    return [
        linea.strip()
        for linea in ruta.read_text(encoding="utf-8-sig").splitlines()
        if linea.strip() and not linea.lstrip().startswith("#")
    ]


# ==========================================
# SESION
# ==========================================

CODIGO_CANCELADO = 130  # con este codigo termina el proceso si se cancelo desde la ventana


class Cancelado(BaseException):
    """BaseException: los 'except Exception' de cada registro no deben tragarsela."""


def revisar_cancelacion():
    """La ventana cancela cerrando stdin. Se llama solo donde es seguro parar,
    nunca entre pulsar guardar y anotar el resultado. En una consola no hace nada."""
    if sys.platform != "win32":
        return
    import ctypes
    import msvcrt
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    tuberia = ctypes.c_void_p(msvcrt.get_osfhandle(sys.stdin.fileno()))
    if (not kernel32.PeekNamedPipe(tuberia, None, 0, None, None, None)
            and ctypes.get_last_error() == 109):  # ERROR_BROKEN_PIPE: la ventana la cerro
        raise Cancelado


def esperar_al_usuario(mensaje):
    """Pide ENTER. El prefijo [ESPERA] es lo que hace que la GUI habilite Continuar,
    asi que todas las pausas tienen que pasar por aqui. Sin consola devuelve False."""
    print(f"[ESPERA] {mensaje}", flush=True)
    try:
        input()
        return True
    except EOFError:
        revisar_cancelacion()
        print("Sin consola para esperar.", flush=True)
        return False


def iniciar_sesion(page):
    page.goto(INDEX_URL, wait_until="domcontentloaded", timeout=60000)
    if "/login" in page.url.lower():
        esperar_al_usuario(
            "Inicia sesion y resuelve el CAPTCHA en el navegador, luego pulsa Continuar.")
        page.goto(INDEX_URL, wait_until="domcontentloaded", timeout=60000)
    if "/login" in page.url.lower():
        raise RuntimeError("No se inicio sesion: el portal sigue mostrando el login.")
    try:
        page.locator("form#w0 select#item_category_id").wait_for(state="attached", timeout=15000)
    except Exception:
        raise RuntimeError(
            f"No se reconocio el buscador en {page.url}; revisa si la sesion es valida.") from None
    print("Sesion lista.")


def obtener_html(sesion, url):
    respuesta = sesion.get(url, timeout=60000)
    try:
        if "/login" in respuesta.url.lower():
            raise RuntimeError("Sesion expirada.")
        if not respuesta.ok:
            raise RuntimeError(f"El portal respondio HTTP {respuesta.status}.")
        return Selector(respuesta.body(), url=respuesta.url)
    finally:
        respuesta.dispose()


# ==========================================
# CATEGORIAS
# ==========================================

def catalogo_categorias(documento):
    catalogo = {}
    for opcion in documento.css("form#w0 select#item_category_id option"):
        valor = opcion.attrib.get("value", "").strip()
        nombre = opcion.get_all_text(separator=" ").strip()
        if valor and nombre:
            catalogo[normalizar(nombre)] = (valor, nombre)
    if not catalogo:
        raise RuntimeError("No se pudo leer el listado de Item Category.")
    return catalogo


def resolver_categorias(nombres, catalogo):
    """Devuelve [(etiqueta, id)]. Acepta nombre exacto, coincidencia parcial unica o id."""
    por_id = {valor: nombre for valor, nombre in catalogo.values()}
    resueltas, errores = [], []
    for nombre in nombres:
        clave = normalizar(nombre)
        if clave in catalogo:
            valor, etiqueta = catalogo[clave]
            resueltas.append((etiqueta, valor))
            continue
        if nombre.strip().isdigit() and nombre.strip() in por_id:
            resueltas.append((por_id[nombre.strip()], nombre.strip()))
            continue
        parciales = [v for k, v in catalogo.items() if clave in k]
        if len(parciales) == 1:
            valor, etiqueta = parciales[0]
            resueltas.append((etiqueta, valor))
        elif not parciales:
            errores.append(f"  '{nombre}': no existe esa Item Category.")
        else:
            muestra = ", ".join(e for _, e in parciales[:5])
            errores.append(f"  '{nombre}': ambigua ({len(parciales)} coincidencias): {muestra}...")
    if errores:
        raise RuntimeError("Item Category no resueltas:\n" + "\n".join(errores))
    return resueltas


# ==========================================
# CONSULTA
# ==========================================

def filas_registro(documento):
    tabla = documento.css("table.table-striped.table-bordered").first
    if tabla is None:
        raise RuntimeError("No se encontro la tabla de registros.")
    posiciones = {
        normalizar(titulo.get_all_text(separator=" ")): i
        for i, titulo in enumerate(tabla.css("thead tr th"))
    }
    registros = []
    for fila in tabla.css("tbody tr"):
        enlace = fila.css(f'a[href*="{RUTA}/update?id="]').first
        if enlace is None:  # fila "No results found."
            continue
        celdas = fila.css("td")

        def valor(columna):
            i = posiciones.get(normalizar(columna))
            if i is None or i >= len(celdas):
                return ""
            return celdas[i].get_all_text(separator=" ").strip()

        identificador = re.search(r"[?&]id=(\d+)", enlace.attrib.get("href", ""))
        registros.append({
            "ID": identificador.group(1) if identificador else "",
            "Statement number": valor("Statement number"),
            "BTS": valor("BTS"),
            "Item Category": valor("Item Category"),
        })
    return registros


def consultar_bts_categoria(sesion, bts, cat_id):
    filtros = {"bts_code": bts}
    if cat_id:
        filtros["item_category_id"] = cat_id
    return buscar(sesion, filtros)


def buscar(sesion, filtros):
    """(url, registros) del listado con esos filtros, siguiendo la paginacion."""
    url = INDEX_URL + "?" + urlencode(filtros)
    encontrados, visitadas, actual = {}, set(), url
    while actual not in visitadas:
        visitadas.add(actual)
        documento = obtener_html(sesion, actual)
        for registro in filas_registro(documento):
            encontrados.setdefault(registro["ID"], registro)
        siguiente = documento.css("ul.pagination li.next:not(.disabled) a").first
        href = siguiente.attrib.get("href") if siguiente is not None else None
        if not href:
            break
        actual = urljoin(actual, href)
    return url, list(encontrados.values())


# ==========================================
# SALIDA
# ==========================================

def guardar_csv_verificar(ruta, datos, anexar=False):
    ruta.parent.mkdir(parents=True, exist_ok=True)
    with ruta.open("a" if anexar else "w", newline="", encoding="utf-8-sig") as archivo:
        escritor = csv.DictWriter(archivo, fieldnames=COLUMNAS_VERIFICAR, delimiter=";", extrasaction="ignore")
        if not anexar:
            escritor.writeheader()
        escritor.writerows(datos)


# ==========================================
# PRINCIPAL
# ==========================================

def main_verificar():
    parser = argparse.ArgumentParser(
        description="Verifica existencia de registros por BTS e Item Category")
    parser.add_argument("--bts", type=Path, default=AQUI / "bts.txt")
    parser.add_argument("--categorias", type=Path, default=AQUI / "item_category.txt")
    parser.add_argument("--salida", type=Path, default=AQUI / "resultados" / "registros.csv")
    parser.add_argument("--perfil", type=Path, default=PERFIL)
    args = parser.parse_args()

    listado_bts = leer_bts(args.bts)
    listado_cat = leer_lineas(args.categorias, PLANTILLA_CAT)
    if not listado_bts:
        print(f"Agrega al menos una BTS en {args.bts}")
        return 1

    with sync_playwright() as p:
        context = p.chromium.launch_persistent_context(
            user_data_dir=str(args.perfil), headless=False,
            viewport={"width": 1500, "height": 900},
        )
        try:
            page = context.pages[0] if context.pages else context.new_page()
            sesion = context.request
            try:
                iniciar_sesion(page)
                catalogo = catalogo_categorias(obtener_html(sesion, INDEX_URL))
                categorias = (resolver_categorias(listado_cat, catalogo) if listado_cat
                              else [("TODAS", "")])
            except RuntimeError as error:
                print(f"[ERROR] {error}")
                return 1
            total = len(listado_bts) * len(categorias)
            print(f"{len(listado_bts)} BTS x {len(categorias)} categoria(s) = {total} consultas.\n")

            guardar_csv_verificar(args.salida, [])
            con_registros = 0
            for bts, partner in listado_bts.items():
                for etiqueta, cat_id in categorias:
                    try:
                        url, registros = consultar_bts_categoria(sesion, bts, cat_id)
                    except Exception as error:
                        print(f"[ERROR] {bts} | {etiqueta}: {error}")
                        continue
                    con_registros += bool(registros)
                    guardar_csv_verificar(args.salida, [{
                        "BTS": bts,
                        "Partner": partner,
                        "Item Category": etiqueta,
                        "Existe": "SI" if registros else "NO",
                        "Registros": len(registros),
                        "Statements": " | ".join(r["Statement number"] for r in registros),
                        "IDs": " | ".join(r["ID"] for r in registros),
                        "URL": url,
                    }], anexar=True)
                    marca = "OK" if registros else "--"
                    print(f"[{marca}] {bts} | {etiqueta}: {len(registros)} registro(s)")

            print("\n========== RESUMEN ==========")
            print(f"Consultas: {total}")
            print(f"Con registros: {con_registros}")
            print(f"Sin registros: {total - con_registros}")
            print(f"\nArchivo: {args.salida}")
        finally:
            context.close()
    return 0


# ======================================================================
# Crear
# Llena el formulario de create para los registros faltantes. Por defecto NO guarda nada.
# ======================================================================

CREATE_URL = PORTAL + "/create"
ARCHIVOS = AQUI / "ArchivoCargar"

# Hora fija: si el horario importa, pasarla como parametro.
HORA_FIN = "13:00:00"

CAMPO_STATEMENT = f"#{FORMULARIO}-name"
CAMPO_POZOS = f"#{FORMULARIO}-pozos_num"
CAMPO_ARCHIVO = f"#{FORMULARIO}-file_path"
CAMPO_INICIO = f"#{FORMULARIO}-start_at"
CAMPO_FIN = f"#{FORMULARIO}-end_at"
CAMPO_DESCRIPCION = f"#{FORMULARIO}-description"
SELECT_PARTNER = f"{FORMULARIO}-partner_id"
SELECT_BTS = f"{FORMULARIO}-bts_code"
SELECT_CATEGORIA = "item-cate-id"

# Categorias que ademas llevan Pozos Num, y el valor que les toca.
# Se compara normalizado (sin tildes ni mayusculas) contra la etiqueta del portal.
POZOS = "1"
CATEGORIAS_CON_POZOS = ("pozo demo",)


def fin_de_anio():
    return f"{date.today().year}-12-31 {HORA_FIN}"


def archivo_para_cargar(carpeta):
    archivos = [a for a in carpeta.glob("*") if a.is_file()]
    if not archivos:
        raise RuntimeError(f"No hay ningun archivo en {carpeta}.")
    if len(archivos) > 1:
        nombres = ", ".join(a.name for a in archivos)
        raise RuntimeError(f"Hay {len(archivos)} archivos en {carpeta}; deja solo uno: {nombres}")
    return archivos[0]


def pendientes(ruta):
    """Filas de la verificacion sin registro creado."""
    with ruta.open(encoding="utf-8-sig", newline="") as archivo:
        return [
            {
                "BTS": fila.get("BTS", "").strip(),
                "Partner": fila.get("Partner", "").strip(),
                "Item Category": fila.get("Item Category", "").strip(),
            }
            for fila in csv.DictReader(archivo, delimiter=";")
            if fila.get("Existe", "").strip().upper() == "NO"
            and fila.get("BTS", "").strip()
            and fila.get("Item Category", "").strip() not in ("", "TODAS")
        ]


FORMATO_STATEMENT = "Statement Number;Partner;BTS;Item Category"


def fila_statement(linea):
    """'Statement;Partner;BTS;Item Category' -> dict, o None si esta mal. Partner puede ir vacio."""
    partes = [x.strip() for x in linea.split(";", 3)]
    if len(partes) != 4 or not (partes[0] and partes[2] and partes[3]):
        return None
    return dict(zip(("Statement", "Partner", "BTS", "Item Category"), partes))


def ya_creados(registros, statement, categoria):
    """IDs del portal con ese Statement exacto y esa Item Category (como la elige elegir_opcion)."""
    categoria = normalizar(categoria)
    return [r["ID"] for r in registros
            if normalizar(r["Statement number"]) == normalizar(statement)
            and categoria in normalizar(r["Item Category"])]


def con_statement(ruta):
    filas = []
    for linea in leer_lineas(ruta, f"# {FORMATO_STATEMENT}\n"):
        fila = fila_statement(linea)
        if fila is None:
            raise RuntimeError(f"Linea mal formada ({FORMATO_STATEMENT}): {linea!r}")
        filas.append(fila)
    return filas


# ==========================================
# SELECTS
# ==========================================

def coincidencia(select_id, texto, candidatas):
    """Elige por texto normalizado: exacta, o parcial si es la unica."""
    objetivo = normalizar(texto)
    exactas = [par for par in candidatas if normalizar(par[1]) == objetivo]
    if exactas:
        return exactas[0]
    parciales = [par for par in candidatas if objetivo in normalizar(par[1])]
    if not parciales:
        muestra = ", ".join(t for _, t in candidatas[:5])
        raise RuntimeError(f"{select_id}: '{texto}' no aparece. Hay {len(candidatas)}: {muestra}...")
    if len(parciales) > 1:
        muestra = ", ".join(t for _, t in parciales[:5])
        raise RuntimeError(f"{select_id}: '{texto}' es ambiguo entre {len(parciales)}: {muestra}")
    return parciales[0]


def elegir_opcion(page, select_id, texto):
    """Select estatico que select2 mantiene oculto: se fija por valor."""
    opciones = page.locator(f"#{select_id} option").evaluate_all(
        "os => os.map(o => [o.value, o.textContent.trim()])")
    valor, etiqueta = coincidencia(select_id, texto, [(v, t) for v, t in opciones if v])
    # force: select2 oculta el <select> real; el change que dispara actualiza su vista.
    page.select_option(f"#{select_id}", value=valor, force=True)
    return etiqueta


def elegir_select2(page, select_id, texto):
    """Abre el select2, busca el texto y elige la opcion que coincide exacto."""
    page.locator(f"#select2-{select_id}-container").click()
    busqueda = page.locator(".select2-container--open input.select2-search__field")
    busqueda.wait_for(state="visible", timeout=10000)
    busqueda.press_sequentially(texto, delay=25)  # keyup por caracter: dispara el AJAX
    opciones = page.locator(".select2-container--open li.select2-results__option")
    try:
        page.wait_for_selector(
            ".select2-container--open li.select2-results__option:not(.loading-results)",
            timeout=20000)
    except Exception:
        raise RuntimeError(f"{select_id}: el buscador no devolvio resultados para '{texto}'.") from None
    textos = [t.strip() for t in opciones.all_inner_texts()]
    indice, etiqueta = coincidencia(select_id, texto, list(enumerate(textos)))
    opciones.nth(indice).click()
    return etiqueta


def lleva_pozos(categoria):
    objetivo = normalizar(categoria)
    return any(clave in objetivo for clave in CATEGORIAS_CON_POZOS)


def poner_pozos(page, valor=POZOS):
    """Teclea Pozos Num y comprueba que quedo. Mismo campo en create y en update."""
    campo = page.locator(CAMPO_POZOS)
    if not campo.count():
        raise RuntimeError("la pagina no tiene el campo Pozos Num.")
    campo.click()
    page.keyboard.press("Control+a")
    campo.press_sequentially(valor, delay=10)
    campo.blur()
    page.wait_for_timeout(300)
    actual = page.input_value(CAMPO_POZOS).strip()
    if actual != valor:
        raise RuntimeError(f"Pozos Num quedo en '{actual}' y no en {valor}.")
    return actual


def valor_select2(page, select_id):
    # El contenedor incluye la "x" de limpiar en su propia linea; interesa la ultima.
    texto = page.locator(f"#select2-{select_id}-container").inner_text()
    return texto.strip().splitlines()[-1].strip() if texto.strip() else ""


# ==========================================
# LLENADO
# ==========================================

BOTON_CREAR = "form button[type=submit]"
COLUMNAS_CREADOS = ["BTS", "Item Category", "Partner", "Statement Number", "Resultado", "URL"]


def guardar_creado(page):
    """Pulsa CREATE y comprueba que el portal lo acepto. Devuelve la URL resultante."""
    try:
        with page.expect_navigation(wait_until="domcontentloaded", timeout=60000):
            page.locator(BOTON_CREAR).first.click()
    except Exception:
        pass  # sin navegacion: la validacion del portal lo freno
    if f"{RUTA}/create" in page.url:
        avisos = [a.strip() for a in page.locator(".has-error .help-block").all_inner_texts()
                  if a.strip()]
        raise RuntimeError("no se guardo: " + (" | ".join(avisos) or "el portal no respondio"))
    return page.url


def anotar_creado(ruta, fila):
    """Bitacora de lo que se creo: una fila por intento, escrita al momento."""
    nuevo = not ruta.exists()
    with ruta.open("a", newline="", encoding="utf-8-sig") as archivo:
        escritor = csv.DictWriter(archivo, fieldnames=COLUMNAS_CREADOS,
                                  delimiter=";", extrasaction="ignore")
        if nuevo:
            escritor.writeheader()
        escritor.writerow(fila)


def bloquear_guardado(route):
    """Red de seguridad: mientras solo se llena, ningun POST llega al portal."""
    es_post = route.request.method.upper() == "POST"
    # Yii postea al mismo URL para validar; esa solo devuelve JSON y debe pasar,
    # porque es la que refresca los avisos. El envio real no lleva esa cabecera.
    es_validacion = route.request.headers.get("x-requested-with", "").lower() == "xmlhttprequest"
    if es_post and not es_validacion:
        print(f"  [BLOQUEADO] envio del formulario a {route.request.url}")
        route.abort()
    else:
        route.fallback()


def llenar_formulario(page, registro, archivo, pozos_num=POZOS, pozos_categorias=None):
    bts = registro["BTS"]

    page.goto(CREATE_URL, wait_until="domcontentloaded", timeout=60000)
    if "/login" in page.url.lower():
        raise RuntimeError("Sesion expirada.")

    if registro["Partner"]:
        elegir_opcion(page, SELECT_PARTNER, registro["Partner"])
    else:
        print(f"  Aviso: {bts} no trae Partner en el Excel; ese campo queda vacio.")
    bts_oficial = elegir_select2(page, SELECT_BTS, bts)   # unico con busqueda remota
    categoria = elegir_opcion(page, SELECT_CATEGORIA, registro["Item Category"])

    # POZO DEMO lleva Pozos Num desde el create: asi no hace falta el pase de update.
    # Si se eligieron categorias a mano, mandan esas y solo esas.
    lleva = (registro["Item Category"] in pozos_categorias if pozos_categorias
             else lleva_pozos(categoria))
    pozos = poner_pozos(page, pozos_num) if lleva else ""

    # Nombre tal como lo escribe el portal, no como venia en el Excel.
    etiqueta = f"{bts_oficial} - {categoria}"
    page.set_input_files(CAMPO_ARCHIVO, str(archivo))
    page.fill(CAMPO_DESCRIPCION, etiqueta)

    # Statement se teclea de verdad y se sale con un clic: los select2 ya hicieron
    # validar el formulario cuando estaba vacio, y Yii solo revalida un campo si su
    # valor cambia de verdad. Asi se va el aviso "cannot be blank".
    campo = page.locator(CAMPO_STATEMENT)
    campo.click()
    page.keyboard.press("Control+a")
    campo.press_sequentially(registro.get("Statement") or etiqueta, delay=10)
    page.locator(CAMPO_DESCRIPCION).click()
    page.wait_for_timeout(800)

    # End At al final y por JS: enfocarlo abre el calendario, que tapa el campo BTS
    # y al cerrarse pisa la fecha con la de hoy.
    page.evaluate(
        """([selector, valor]) => {
            const campo = document.querySelector(selector);
            campo.value = valor;
            campo.dispatchEvent(new Event('input', {bubbles: true}));
            campo.dispatchEvent(new Event('change', {bubbles: true}));
        }""",
        [CAMPO_FIN, fin_de_anio()])
    if page.input_value(CAMPO_FIN).strip() != fin_de_anio():
        raise RuntimeError(
            f"End At quedo en '{page.input_value(CAMPO_FIN)}' y no en {fin_de_anio()}.")

    # Los avisos pueden ser de cuando el formulario estaba vacio: los select2 hacen
    # validar antes de que se llenen los textos y Yii no reintenta porque, desde su
    # cache, el valor no cambio. No se fuerza revalidar: yiiActiveForm('validate', true)
    # ENVIA el formulario si no encuentra errores.
    avisos = [a.strip() for a in page.locator(".has-error .help-block").all_inner_texts()
              if a.strip()]

    return {
        "Statement Number": page.input_value(CAMPO_STATEMENT),
        "File Path": Path(page.input_value(CAMPO_ARCHIVO)).name,
        "Start At": page.input_value(CAMPO_INICIO) or "(VACIO - es obligatorio)",
        "End at": page.input_value(CAMPO_FIN),
        "Partner": valor_select2(page, SELECT_PARTNER),
        "BTS": valor_select2(page, SELECT_BTS),
        "Item Category": valor_select2(page, SELECT_CATEGORIA),
        "Pozos Num": pozos or "(no aplica)",
        "Description": page.input_value(CAMPO_DESCRIPCION),
        "Avisos del formulario": (" | ".join(avisos) + "  (pueden ser previos al llenado)"
                                  if avisos else "ninguno"),
    }


def main_crear():
    parser = argparse.ArgumentParser(
        description="Llena el formulario de create para los registros faltantes (sin guardar)")
    origen = parser.add_mutually_exclusive_group(required=True)
    origen.add_argument("--registros", type=Path,
                        help="CSV de la verificacion (registros.csv)")
    origen.add_argument("--entrada", type=Path,
                        help="TXT 'Statement;Partner;BTS;Item Category'")
    parser.add_argument("--archivos", type=Path, default=ARCHIVOS)
    parser.add_argument("--capturas", type=Path, help="Carpeta donde guardar las capturas")
    parser.add_argument("--perfil", type=Path, default=PERFIL)
    parser.add_argument("--guardar", choices=("no", "uno", "todos"), default="no",
                        help="no: solo llena; uno: crea el primero; todos: crea la lista")
    parser.add_argument("--pozos", default=POZOS,
                        help=f"valor de Pozos Num (por defecto {POZOS})")
    parser.add_argument("--pozos-categoria", action="append",
                        help="Item Category que lleva Pozos Num, tal como viene en la entrada; "
                             "se puede repetir. Sin esto, solo POZO DEMO")
    args = parser.parse_args()

    try:
        faltantes = con_statement(args.entrada) if args.entrada else pendientes(args.registros)
        archivo = archivo_para_cargar(args.archivos)
    except (OSError, csv.Error, RuntimeError) as error:
        print(f"[ERROR] {error}")
        return 1
    if not faltantes:
        print("No hay registros faltantes en la verificacion.")
        return 0

    if args.guardar == "uno":
        faltantes = faltantes[:1]
    # Con --entrada (pestana Crear) no se deja ningun reporte: ni capturas ni creados.csv.
    reportar = args.registros is not None
    if reportar:
        capturas = args.capturas or args.registros.parent / "capturas"
        capturas.mkdir(parents=True, exist_ok=True)
        creados = args.registros.parent / "creados.csv"
    print(f"Archivo a cargar: {archivo.name}")
    print(f"End at: {fin_de_anio()}")
    modo = {"no": "solo llenar, SIN guardar",
            "uno": "crear 1 registro",
            "todos": f"crear {len(faltantes)} registros"}[args.guardar]
    print(f"Faltantes: {len(faltantes)} — modo: {modo}\n")

    with sync_playwright() as p:
        context = p.chromium.launch_persistent_context(
            user_data_dir=str(args.perfil), headless=False,
            viewport={"width": 1500, "height": 950},
        )
        try:
            page = context.pages[0] if context.pages else context.new_page()
            if args.guardar == "no":
                page.route(f"**{RUTA}/create*", bloquear_guardado)
            page.goto(CREATE_URL, wait_until="domcontentloaded", timeout=60000)
            if "/login" in page.url.lower():
                esperar_al_usuario(
                    "Inicia sesion y resuelve el CAPTCHA en el navegador, luego pulsa Continuar.")
                page.goto(CREATE_URL, wait_until="domcontentloaded", timeout=60000)
                if "/login" in page.url.lower():
                    print("[ERROR] No se inicio sesion.")
                    return 1

            hechos = 0
            for numero, registro in enumerate(faltantes, 1):
                revisar_cancelacion()
                etiqueta = f"{registro['BTS']} - {registro['Item Category']}"
                print(f"--- {numero}/{len(faltantes)}: {etiqueta}")
                if registro.get("Statement"):  # con --registros ya viene de una verificacion
                    try:
                        _, en_portal = buscar(context.request, {"name": registro["Statement"]})
                        ids = ya_creados(en_portal, registro["Statement"], registro["Item Category"])
                    except Exception as error:
                        print(f"[ERROR] {etiqueta}: no se pudo revisar si ya existe: {error}")
                        continue
                    if ids:
                        print(f"  [OMITIDO] ya existe en el portal (ID {', '.join(ids)}); no se crea.")
                        continue
                try:
                    valores = llenar_formulario(page, registro, archivo, args.pozos,
                                                args.pozos_categoria)
                except Exception as error:
                    print(f"[ERROR] {etiqueta}: {error}")
                    continue
                for campo, valor in valores.items():
                    print(f"  {campo}: {valor}")
                if reportar:
                    captura = capturas / f"{numero:03d}_{registro['BTS']}.png".replace("/", "_")
                    page.screenshot(path=str(captura), full_page=True)
                    print(f"  Captura: {captura}")

                if args.guardar == "no":
                    if not esperar_al_usuario(
                            "Formulario lleno y SIN guardar. ENTER para el siguiente..."):
                        return 0
                    continue

                revisar_cancelacion()
                try:
                    url = guardar_creado(page)
                    resultado, hechos = "CREADO", hechos + 1
                    print(f"  CREADO -> {url}")
                except Exception as error:
                    resultado, url = str(error), page.url
                    print(f"[ERROR] {etiqueta}: {error}")
                if reportar:
                    anotar_creado(creados, {
                        "BTS": registro["BTS"], "Item Category": registro["Item Category"],
                        "Partner": registro["Partner"],
                        "Statement Number": valores["Statement Number"],
                        "Resultado": resultado, "URL": url,
                    })

            if args.guardar == "no":
                print("\nListo. No se guardo ningun registro.")
            else:
                print(f"\nCreados: {hechos} de {len(faltantes)}."
                      + (f" Detalle: {creados}" if reportar else ""))
        finally:
            context.close()
    return 0


# ======================================================================
# Actualizar Statement
# Completa el formulario de update: cambia el Statement Number y vuelve a elegir la BTS.
#
# Entrada: actualizar_statement.txt con una linea por registro, 'BTS;ID;Statement Number'.
# Se navega solo por el ID. Por defecto solo llena (bloquea el POST); con --guardar pulsa Update.
# ======================================================================

URL = PORTAL + "/update?id={}"
ENTRADA_STATEMENT = AQUI / "actualizar_statement.txt"
BOTON_UPDATE = "form button[type=submit]"
FORMATO_ACTUALIZAR = "BTS;ID;Statement"

PLANTILLA_ACTUALIZAR = (
    "# Una linea por registro: BTS;ID;Statement Number\n"
    "# Ejemplo: SITIO001;1001;SITIO001 - POZO DEMO\n"
)
COLUMNAS_STATEMENT = ["ID", "BTS", "Statement antes", "Statement", "Resultado", "URL"]


def fila_update(linea):
    """'BTS;ID;Statement' -> (bts, id, statement), o None si esta mal."""
    partes = tuple(p.strip() for p in linea.split(";", 2))
    return partes if len(partes) == 3 and all(partes) and partes[1].isdecimal() else None


def leer_filas_actualizar(ruta):
    """[(bts, id, statement)] desde lineas 'BTS;ID;Statement'."""
    filas = []
    for linea in leer_lineas(ruta, PLANTILLA_ACTUALIZAR):
        fila = fila_update(linea)
        if fila is None:
            raise RuntimeError(f"Linea mal formada ({FORMATO_ACTUALIZAR}): {linea!r}")
        filas.append(fila)
    return filas


def poner_statement(page, texto):
    campo = page.locator(CAMPO_STATEMENT)
    if not campo.count():
        raise RuntimeError("la pagina no tiene el campo Statement Number.")
    campo.click()
    page.keyboard.press("Control+a")
    campo.press_sequentially(texto, delay=10)
    campo.blur()
    page.wait_for_timeout(300)
    actual = page.input_value(CAMPO_STATEMENT).strip()
    if actual != texto:
        raise RuntimeError(f"Statement quedo en '{actual}' y no en '{texto}'.")


def llenar_statement(page, bts, idd, statement):
    page.goto(URL.format(idd), wait_until="domcontentloaded", timeout=60000)
    if "/login" in page.url.lower():
        raise RuntimeError("Sesion expirada.")
    antes = page.input_value(CAMPO_STATEMENT).strip()
    poner_statement(page, statement)
    bts_oficial = elegir_select2(page, SELECT_BTS, bts)
    return antes, bts_oficial


def guardar(page):
    """Pulsa UPDATE y comprueba que el portal lo acepto."""
    try:
        with page.expect_navigation(wait_until="domcontentloaded", timeout=60000):
            page.locator(BOTON_UPDATE).first.click()
    except Exception:
        pass  # sin navegacion: la validacion del portal lo freno
    # Guardado = volvio al listado; login o un error de red no cuentan.
    if f"{RUTA}/index" not in page.url:
        avisos = [a.strip() for a in page.locator(".has-error .help-block").all_inner_texts()
                  if a.strip()]
        raise RuntimeError("no se guardo: " + (" | ".join(avisos) or "el portal no respondio"))
    return page.url


def anotar(ruta, fila, columnas=COLUMNAS_STATEMENT):
    nuevo = not ruta.exists()
    with ruta.open("a", newline="", encoding="utf-8-sig") as archivo:
        escritor = csv.DictWriter(archivo, fieldnames=columnas, delimiter=";",
                                  extrasaction="ignore")
        if nuevo:
            escritor.writeheader()
        escritor.writerow(fila)


def main_actualizar():
    parser = argparse.ArgumentParser(
        description="Cambia Statement Number y BTS en el formulario de update")
    parser.add_argument("--entrada", type=Path, default=ENTRADA_STATEMENT,
                        help="txt con lineas 'BTS;ID;Statement'")
    parser.add_argument("--perfil", type=Path, default=PERFIL)
    parser.add_argument("--guardar", choices=("no", "uno", "todos"), default="no",
                        help="no: solo llena; uno: guarda el primero; todos: guarda la lista")
    args = parser.parse_args()

    try:
        filas = leer_filas_actualizar(args.entrada)
    except (OSError, RuntimeError) as error:
        print(f"[ERROR] {error}")
        return 1
    if not filas:
        print(f"No hay lineas en {args.entrada}.")
        return 0

    if args.guardar == "uno":
        filas = filas[:1]
    capturas = args.entrada.parent / "resultados" / "capturas_statement"
    capturas.mkdir(parents=True, exist_ok=True)
    bitacora = args.entrada.parent / "resultados" / "statements.csv"
    modo = {"no": "solo llenar, SIN guardar",
            "uno": "actualizar 1 registro",
            "todos": f"actualizar {len(filas)} registros"}[args.guardar]
    print(f"Registros: {len(filas)} - modo: {modo}\n")

    with sync_playwright() as p:
        context = p.chromium.launch_persistent_context(
            user_data_dir=str(args.perfil), headless=False,
            viewport={"width": 1500, "height": 950},
        )
        try:
            page = context.pages[0] if context.pages else context.new_page()
            if args.guardar == "no":
                page.route(f"**{RUTA}/update*", bloquear_guardado)
            primera = URL.format(filas[0][1])
            page.goto(primera, wait_until="domcontentloaded", timeout=60000)
            if "/login" in page.url.lower():
                esperar_al_usuario(
                    "Inicia sesion y resuelve el CAPTCHA en el navegador, luego pulsa Continuar.")
                page.goto(primera, wait_until="domcontentloaded", timeout=60000)
                if "/login" in page.url.lower():
                    print("[ERROR] No se inicio sesion.")
                    return 1

            hechos = 0
            for numero, (bts, idd, statement) in enumerate(filas, 1):
                revisar_cancelacion()
                print(f"--- {numero}/{len(filas)}: id {idd} -> {bts} / {statement}")
                fila = {"ID": idd, "BTS": bts, "Statement": statement}
                try:
                    antes, bts_oficial = llenar_statement(page, bts, idd, statement)
                except Exception as error:
                    print(f"[ERROR] id {idd}: {error}")
                    anotar(bitacora, {**fila, "Resultado": str(error), "URL": page.url})
                    continue
                fila.update({"BTS": bts_oficial, "Statement antes": antes})
                print(f"  Statement: '{antes}' -> '{statement}'")
                print(f"  BTS: {bts_oficial}")
                avisos = [a.strip() for a
                          in page.locator(".has-error .help-block").all_inner_texts() if a.strip()]
                print(f"  Avisos del formulario: {' | '.join(avisos) or 'ninguno'}")
                page.screenshot(path=str(capturas / f"{numero:03d}_{idd}.png"), full_page=True)

                if args.guardar == "no":
                    if not esperar_al_usuario(
                            "Formulario lleno y SIN guardar. ENTER para el siguiente..."):
                        return 0
                    continue

                revisar_cancelacion()
                try:
                    url = guardar(page)
                    resultado, hechos = "ACTUALIZADO", hechos + 1
                    print(f"  ACTUALIZADO -> {url}")
                except Exception as error:
                    resultado, url = str(error), page.url
                    print(f"[ERROR] id {idd}: {error}")
                anotar(bitacora, {**fila, "Resultado": resultado, "URL": url})

            if args.guardar == "no":
                print("\nListo. No se guardo nada.")
            else:
                print(f"\nActualizados: {hechos} de {len(filas)}. Detalle: {bitacora}")
        finally:
            context.close()
    return 0


# ======================================================================
# Actualizar Partner
# Completa el formulario de update: cambia el Partner y vuelve a elegir la BTS.
#
# Entrada: actualizar_partner.txt con una linea por registro, 'BTS;ID;Partner'.
# Se navega solo por el ID. Por defecto solo llena (bloquea el POST); con --guardar pulsa Update.
# ======================================================================

ENTRADA_PARTNER = AQUI / "actualizar_partner.txt"
FORMATO_PARTNER = "BTS;ID;Partner"
PLANTILLA_PARTNER = (
    "# Una linea por registro: BTS;ID;Partner nuevo\n"
    "# Ejemplo: SITIO001;1001;PROVEEDOR EJEMPLO\n"
)
COLUMNAS_PARTNER = ["ID", "BTS", "Partner antes", "Partner", "Resultado", "URL"]


def leer_filas_partner(ruta):
    """[(bts, id, partner)] desde lineas 'BTS;ID;Partner'."""
    filas = []
    for linea in leer_lineas(ruta, PLANTILLA_PARTNER):
        fila = fila_update(linea)
        if fila is None:
            raise RuntimeError(f"Linea mal formada ({FORMATO_PARTNER}): {linea!r}")
        filas.append(fila)
    return filas


def llenar_partner(page, bts, idd, partner):
    page.goto(URL.format(idd), wait_until="domcontentloaded", timeout=60000)
    if "/login" in page.url.lower():
        raise RuntimeError("Sesion expirada.")
    antes = valor_select2(page, SELECT_PARTNER)
    partner_oficial = elegir_opcion(page, SELECT_PARTNER, partner)
    page.wait_for_timeout(300)
    actual = valor_select2(page, SELECT_PARTNER)
    if actual != partner_oficial:
        raise RuntimeError(f"Partner quedo en '{actual}' y no en '{partner_oficial}'.")
    bts_oficial = elegir_select2(page, SELECT_BTS, bts)
    return antes, partner_oficial, bts_oficial


def main_partner():
    parser = argparse.ArgumentParser(description="Cambia el Partner en el formulario de update")
    parser.add_argument("--entrada", type=Path, default=ENTRADA_PARTNER,
                        help="txt con lineas 'BTS;ID;Partner'")
    parser.add_argument("--perfil", type=Path, default=PERFIL)
    parser.add_argument("--guardar", choices=("no", "uno", "todos"), default="no",
                        help="no: solo llena; uno: guarda el primero; todos: guarda la lista")
    args = parser.parse_args()

    try:
        filas = leer_filas_partner(args.entrada)
    except (OSError, RuntimeError) as error:
        print(f"[ERROR] {error}")
        return 1
    if not filas:
        print(f"No hay lineas en {args.entrada}.")
        return 0

    if args.guardar == "uno":
        filas = filas[:1]
    capturas = args.entrada.parent / "resultados" / "capturas_partner"
    capturas.mkdir(parents=True, exist_ok=True)
    bitacora = args.entrada.parent / "resultados" / "partners.csv"
    modo = {"no": "solo llenar, SIN guardar",
            "uno": "actualizar 1 registro",
            "todos": f"actualizar {len(filas)} registros"}[args.guardar]
    print(f"Registros: {len(filas)} - modo: {modo}\n")

    with sync_playwright() as p:
        context = p.chromium.launch_persistent_context(
            user_data_dir=str(args.perfil), headless=False,
            viewport={"width": 1500, "height": 950},
        )
        try:
            page = context.pages[0] if context.pages else context.new_page()
            if args.guardar == "no":
                page.route(f"**{RUTA}/update*", bloquear_guardado)
            primera = URL.format(filas[0][1])
            page.goto(primera, wait_until="domcontentloaded", timeout=60000)
            if "/login" in page.url.lower():
                esperar_al_usuario(
                    "Inicia sesion y resuelve el CAPTCHA en el navegador, luego pulsa Continuar.")
                page.goto(primera, wait_until="domcontentloaded", timeout=60000)
                if "/login" in page.url.lower():
                    print("[ERROR] No se inicio sesion.")
                    return 1

            hechos = 0
            for numero, (bts, idd, partner) in enumerate(filas, 1):
                revisar_cancelacion()
                print(f"--- {numero}/{len(filas)}: id {idd} -> {bts} / {partner}")
                fila = {"ID": idd, "BTS": bts, "Partner": partner}
                try:
                    antes, partner_oficial, bts_oficial = llenar_partner(page, bts, idd, partner)
                except Exception as error:
                    print(f"[ERROR] id {idd}: {error}")
                    anotar(bitacora, {**fila, "Resultado": str(error), "URL": page.url},
                           COLUMNAS_PARTNER)
                    continue
                fila.update({"BTS": bts_oficial, "Partner": partner_oficial,
                             "Partner antes": antes})
                print(f"  Partner: '{antes}' -> '{partner_oficial}'")
                print(f"  BTS: {bts_oficial}")
                avisos = [a.strip() for a
                          in page.locator(".has-error .help-block").all_inner_texts() if a.strip()]
                print(f"  Avisos del formulario: {' | '.join(avisos) or 'ninguno'}")
                page.screenshot(path=str(capturas / f"{numero:03d}_{idd}.png"), full_page=True)

                if args.guardar == "no":
                    if not esperar_al_usuario(
                            "Formulario lleno y SIN guardar. ENTER para el siguiente..."):
                        return 0
                    continue

                revisar_cancelacion()
                try:
                    url = guardar(page)
                    resultado, hechos = "ACTUALIZADO", hechos + 1
                    print(f"  ACTUALIZADO -> {url}")
                except Exception as error:
                    resultado, url = str(error), page.url
                    print(f"[ERROR] id {idd}: {error}")
                anotar(bitacora, {**fila, "Resultado": resultado, "URL": url}, COLUMNAS_PARTNER)

            if args.guardar == "no":
                print("\nListo. No se guardo nada.")
            else:
                print(f"\nActualizados: {hechos} de {len(filas)}. Detalle: {bitacora}")
        finally:
            context.close()
    return 0


# ======================================================================
# Desactivar
# Desactiva registros en el formulario de update: pone la BTS, Description 'NO LLENAR' y quita Status.
#
# Entrada: desactivar.txt con una linea por registro, 'Statement Number;BTS'.
# El ID se busca en el listado por el Statement Number exacto.
# Por defecto solo llena (bloquea el POST); con --guardar pulsa Update.
# ======================================================================

ENTRADA_DESACTIVAR = AQUI / "desactivar.txt"
FORMATO_DESACTIVAR = "Statement;BTS"
DESCRIPCION = "NO LLENAR"
CAMPO_STATUS = f"#{FORMULARIO}-status"
PLANTILLA_DESACTIVAR = (
    "# Una linea por registro: Statement Number;BTS\n"
    "# Ejemplo: ST-0001;SITIO001\n"
)


def fila_desactivar(linea):
    """'Statement;BTS' -> (statement, bts), o None si esta mal."""
    partes = tuple(p.strip() for p in linea.split(";"))
    return partes if len(partes) == 2 and all(partes) else None


def buscar_id(sesion, statement):
    """ID del unico registro cuyo Statement Number es exactamente ese."""
    _, registros = buscar(sesion, {"name": statement})
    ids = [r["ID"] for r in registros
           if normalizar(r["Statement number"]) == normalizar(statement)]
    if not ids:
        raise RuntimeError(f"no hay ningun registro con Statement '{statement}'.")
    if len(ids) > 1:
        # Varios con el mismo Statement se frenan; si es normal, desactivar todos.
        raise RuntimeError(f"hay {len(ids)} registros con ese Statement (IDs {', '.join(ids)}).")
    return ids[0]


def llenar_desactivar(page, idd, statement, bts):
    page.goto(URL.format(idd), wait_until="domcontentloaded", timeout=60000)
    if "/login" in page.url.lower():
        raise RuntimeError("Sesion expirada.")
    en_pagina = page.input_value(CAMPO_STATEMENT).strip()
    if normalizar(en_pagina) != normalizar(statement):
        raise RuntimeError(f"el id {idd} tiene Statement '{en_pagina}', no '{statement}'.")
    bts_oficial = elegir_select2(page, SELECT_BTS, bts)
    page.fill(CAMPO_DESCRIPCION, DESCRIPCION)
    page.uncheck(CAMPO_STATUS)
    page.wait_for_timeout(300)
    if page.is_checked(CAMPO_STATUS):
        raise RuntimeError("Status sigue marcado.")
    return bts_oficial


def main_desactivar():
    parser = argparse.ArgumentParser(description="Desactiva registros en el formulario de update")
    parser.add_argument("--entrada", type=Path, default=ENTRADA_DESACTIVAR,
                        help="txt con lineas 'Statement;BTS'")
    parser.add_argument("--perfil", type=Path, default=PERFIL)
    parser.add_argument("--guardar", choices=("no", "uno", "todos"), default="no",
                        help="no: solo llena; uno: guarda el primero; todos: guarda la lista")
    args = parser.parse_args()

    filas = []
    for linea in leer_lineas(args.entrada, PLANTILLA_DESACTIVAR):
        fila = fila_desactivar(linea)
        if fila is None:
            print(f"[ERROR] Linea mal formada ({FORMATO_DESACTIVAR}): {linea!r}")
            return 1
        filas.append(fila)
    if not filas:
        print(f"No hay lineas en {args.entrada}.")
        return 0
    if args.guardar == "uno":
        filas = filas[:1]
    bitacora = args.entrada.parent / "resultados" / "desactivados.csv"
    bitacora.parent.mkdir(parents=True, exist_ok=True)
    modo = {"no": "solo llenar, SIN guardar", "uno": "desactivar 1 registro",
            "todos": f"desactivar {len(filas)} registros"}[args.guardar]
    print(f"Registros: {len(filas)} - modo: {modo}\n")

    with sync_playwright() as p:
        context = p.chromium.launch_persistent_context(
            user_data_dir=str(args.perfil), headless=False,
            viewport={"width": 1500, "height": 950},
        )
        try:
            page = context.pages[0] if context.pages else context.new_page()
            if args.guardar == "no":
                page.route(f"**{RUTA}/update*", bloquear_guardado)
            page.goto(INDEX_URL, wait_until="domcontentloaded", timeout=60000)
            if "/login" in page.url.lower():
                esperar_al_usuario(
                    "Inicia sesion y resuelve el CAPTCHA en el navegador, luego pulsa Continuar.")
                page.goto(INDEX_URL, wait_until="domcontentloaded", timeout=60000)
                if "/login" in page.url.lower():
                    print("[ERROR] No se inicio sesion.")
                    return 1

            hechos = 0
            for numero, (statement, bts) in enumerate(filas, 1):
                revisar_cancelacion()
                print(f"--- {numero}/{len(filas)}: {statement} -> {bts}")
                fila = {"BTS": bts, "Statement": statement}
                try:
                    idd = buscar_id(context.request, statement)
                    fila["ID"] = idd
                    print(f"  ID: {idd}")
                    fila["BTS"] = llenar_desactivar(page, idd, statement, bts)
                except Exception as error:
                    print(f"[ERROR] {statement}: {error}")
                    anotar(bitacora, {**fila, "Resultado": str(error), "URL": page.url})
                    continue
                print(f"  BTS: {fila['BTS']} | Description: {DESCRIPCION} | Status: desmarcado")
                avisos = [a.strip() for a
                          in page.locator(".has-error .help-block").all_inner_texts() if a.strip()]
                print(f"  Avisos del formulario: {' | '.join(avisos) or 'ninguno'}")

                if args.guardar == "no":
                    if not esperar_al_usuario(
                            "Formulario lleno y SIN guardar. ENTER para el siguiente..."):
                        return 0
                    continue

                revisar_cancelacion()
                try:
                    url = guardar(page)
                    resultado, hechos = "DESACTIVADO", hechos + 1
                    print(f"  DESACTIVADO -> {url}")
                except Exception as error:
                    resultado, url = str(error), page.url
                    print(f"[ERROR] {statement}: {error}")
                anotar(bitacora, {**fila, "Resultado": resultado, "URL": url})

            if args.guardar == "no":
                print("\nListo. No se guardo nada.")
            else:
                print(f"\nDesactivados: {hechos} de {len(filas)}. Detalle: {bitacora}")
        finally:
            context.close()
    return 0


# ======================================================================
# Lectura
# ======================================================================

BASE = Path(__file__).resolve().parent
PLAN_URL = INDEX_URL
TABLA = "table.table-striped.table-bordered"
COLUMNAS_PORTAL = ("Statement number", "Partner", "BTS", "Item Category", "Description", "Start at", "Process status")
RUTA_DETALLE = f"{RUTA}/{CONFIG['detalle']}"
PARALELO = 6  # peticiones simultáneas al portal; bajar si empieza a dar errores
# Tipo de búsqueda -> (parámetro del formulario del portal, columna donde va el valor buscado, etiqueta)
TIPOS_BUSQUEDA = {
    "statement": ("name", "Statement number", "Statement"),
    "bts": ("bts_code", "BTS", "BTS"),
}
PARAMETROS_FILTRO = ("name", "partner_id", "bts_code", "item_category_id", "is_exported",
                     "status", "start_at", "process_status", "last_update")
CONTEOS_IMAGEN = {
    "imgstatus0": "Imagenes pendientes",
    "imgstatus1": "Imagenes aprobadas",
    "imgstatus2": "Imagenes rechazadas",
}
CONTEOS_ITEM = {
    "itemstatus-0": "Items sin imagenes (estado 0)",
    "itemstatus-1": "Items pendientes (estado 1)",
    "itemstatus-2": "Items con rechazo (estado 2)",
    "itemstatus-3": "Items aprobados (estado 3)",
}
COLUMNAS = (
    *COLUMNAS_PORTAL, "item", "Nombre del item",
    "Imagenes cargadas", "Imagenes esperadas", "Imagenes faltantes", "Cumplimiento (%)",
    *CONTEOS_ITEM.values(), "Items estado desconocido",
    *CONTEOS_IMAGEN.values(), "Imagenes estado desconocido",
)


def valores_unicos(texto):
    """Valores no vacios, sin duplicados y en el orden original."""
    return list(dict.fromkeys(linea.strip() for linea in texto.splitlines() if linea.strip()))


def archivo_entrada(tipo):
    return BASE / ("bts.txt" if tipo == "bts" else "statements.txt")


def descartar_por_categoria(registros, palabras):
    """Quita los registros cuyo Item Category contenga alguna de las palabras (sin distinguir mayusculas)."""
    palabras = [palabra.casefold() for palabra in palabras if palabra.strip()]
    return [registro for registro in registros
            if not any(palabra in registro.get("Item Category", "").casefold() for palabra in palabras)]


async def iniciar_sesion_lectura(page):
    await page.goto(PLAN_URL, wait_until="domcontentloaded", timeout=60000)
    if "/login" in page.url.lower():
        esperar_al_usuario("Inicia sesion y resuelve el CAPTCHA; cuando termines, presiona ENTER.")
        await page.goto(PLAN_URL, wait_until="domcontentloaded")
    await page.locator("form#w0 input#name").wait_for(state="visible", timeout=15000)
    print("Sesion lista.")


# ==========================================
# BUSCAR STATEMENT O BTS
# ==========================================

async def descargar(sesion, url):
    """GET con las cookies del navegador (sin renderizar la página); devuelve el HTML ya parseado."""
    respuesta = await sesion.get(url, timeout=60000)
    try:
        if "/login" in respuesta.url.lower():
            raise RuntimeError("La sesión expiró.")
        if not respuesta.ok:
            raise RuntimeError(f"El portal respondió HTTP {respuesta.status}.")
        return Selector(await respuesta.body(), url=respuesta.url)
    finally:
        await respuesta.dispose()


def _valor_de_lista(opciones, buscado):
    """Si el filtro es una lista desplegable, devuelve el value de la opción que corresponde al texto buscado."""
    objetivo = buscado.casefold()
    exactas = [v for v, t in opciones if v and objetivo in (v.casefold(), t.casefold())]
    if not exactas:
        # Opciones del tipo "SITIO001 - Nombre del sitio"
        exactas = [v for v, t in opciones
                   if v and re.match(re.escape(objetivo) + r"(?![0-9a-z])", t.casefold())]
    if len(exactas) > 1:
        raise RuntimeError(f"'{buscado}' coincide con varias opciones del portal.")
    # Si la lista se carga por AJAX (sin opciones), se envía el texto tal cual.
    return exactas[0] if exactas else buscado


def url_busqueda(formulario, valor, tipo="statement"):
    """Arma la URL que produce el formulario de búsqueda (es un GET), sin tener que llenarlo en el navegador."""
    parametro = TIPOS_BUSQUEDA[tipo][0]
    campo = formulario.css(f'form#w0 [name="{parametro}"]').first
    if campo is None:
        raise RuntimeError(f"El formulario no tiene el campo '{parametro}'.")
    filtro = valor
    if campo.tag.lower() == "select":
        opciones = [(o.attrib.get("value", ""), o.get_all_text(separator="").strip()) for o in campo.css("option")]
        filtro = _valor_de_lista(opciones, valor)
    consulta = dict.fromkeys(PARAMETROS_FILTRO, "")
    consulta[parametro] = filtro
    return f"{PLAN_URL}?{urlencode(consulta)}"


def extraer_registros(documento):
    tabla = documento.css(TABLA).first
    if tabla is None:
        raise RuntimeError("No se encontró la tabla de registros.")
    posiciones = {
        " ".join(titulo.get_all_text(separator=" ").split()).casefold(): i
        for i, titulo in enumerate(tabla.css("thead tr th"))
    }
    faltantes = [columna for columna in COLUMNAS_PORTAL if columna.casefold() not in posiciones]
    if faltantes:
        raise RuntimeError("Columnas no encontradas: " + ", ".join(faltantes))
    indices = [posiciones[columna.casefold()] for columna in COLUMNAS_PORTAL]
    ultimo_indice = max(indices)
    registros = []
    for fila in tabla.css("tbody tr"):
        celdas = fila.xpath("./td | ./th")
        if len(celdas) <= ultimo_indice:
            continue
        registro = {
            columna: celdas[indice].get_all_text(separator="").strip()
            for columna, indice in zip(COLUMNAS_PORTAL, indices)
        }
        anio = re.search(r"(?<!\d)[12]\d{3}(?!\d)", registro["Start at"])
        registro["Start at"] = anio.group() if anio else ""
        link = fila.css(f'a[href*="{RUTA_DETALLE}?"]').first
        if link is not None:
            enlace = urlparse(urljoin(documento.url, link.attrib["href"]))
            item = parse_qs(enlace.query).get("id", [""])[0]
            if enlace.path == RUTA_DETALLE and re.fullmatch(r"[0-9]+", item):
                registro["item"] = item
        registros.append(registro)
    return registros


async def obtener_todos_registros(sesion, url):
    """Lee la tabla de resultados y sigue la paginación, todo por HTTP."""
    registros = []
    visitadas = set()
    while url not in visitadas:
        visitadas.add(url)
        documento = await descargar(sesion, url)
        registros.extend(extraer_registros(documento))
        siguiente = documento.css("ul.pagination li.next:not(.disabled) a").first
        href = siguiente.attrib.get("href") if siguiente is not None else None
        if not href:
            return registros
        url = urljoin(documento.url, href)
    raise RuntimeError("La paginación volvió a una página ya consultada.")


async def leer_resumen_imagenes(sesion, item):
    documento = await descargar(sesion, urljoin(PLAN_URL, RUTA_DETALLE) + f"?id={item}")

    paneles = documento.css("#accordion .panel.item")
    if not paneles:
        raise RuntimeError("No se encontraron los ítems en el HTML de detalle.")

    detalles = []
    for panel in paneles:
        contador = panel.css(".upload-act").first
        texto = contador.get_all_text(separator=" ", strip=True) if contador is not None else ""
        total = re.search(r"Total\s+images\s*:\s*(\d+)\s*/\s*(\d+)", texto, re.I)
        if not total:
            raise RuntimeError(f"Total images no reconocido: {texto}")
        cargadas, esperadas = map(int, total.groups())
        titulo = panel.css(".panel-title a, .panel-title button").first
        if titulo is None:
            titulo = panel.css(".panel-title").first
        nombre = " ".join(titulo.get_all_text(separator=" ").split()) if titulo is not None else ""
        clases = re.findall(r"(?<!\S)itemstatus-\d+(?!\S)", panel.attrib.get("class", ""))
        estado = clases[0] if len(clases) == 1 else None
        estados_fotos = Counter(
            next((clase for clase in foto.attrib.get("class", "").split()
                  if re.fullmatch(r"imgstatus-?\d+", clase)), None)
            for foto in panel.css(".image-a")
        )
        if sum(estados_fotos.values()) != cargadas:
            print(f"Aviso ID {item}: los estados de revisión solo incluyen las fotos presentes en el HTML.")
        detalles.append({
            "Nombre del item": nombre,
            "Imagenes cargadas": cargadas,
            "Imagenes esperadas": esperadas,
            "Imagenes faltantes": max(esperadas - cargadas, 0),
            "Cumplimiento (%)": round(cargadas / esperadas * 100, 2) if esperadas else 0,
            **{columna: int(estado == clave) for clave, columna in CONTEOS_ITEM.items()},
            "Items estado desconocido": int(estado not in CONTEOS_ITEM),
            **{columna: estados_fotos[estado] for estado, columna in CONTEOS_IMAGEN.items()},
            "Imagenes estado desconocido": sum(n for estado, n in estados_fotos.items() if estado not in CONTEOS_IMAGEN),
        })
    return detalles


async def consultar(sesion, valor, args, formulario, turnos):
    """Filas del CSV para un valor buscado; turnos limita las peticiones simultáneas."""
    _, columna_buscada, etiqueta = TIPOS_BUSQUEDA[args.tipo]
    try:
        async with turnos:
            registros = await obtener_todos_registros(sesion, url_busqueda(formulario, valor, args.tipo))
    except Exception as error:
        print(f"Error {etiqueta} {valor}: {error}")
        return []
    print(f"{etiqueta} {valor}: {len(registros)} registro(s) encontrado(s).")
    if registros:
        quedan = descartar_por_categoria(registros, args.omitir)
        if len(quedan) != len(registros):
            print(f"{etiqueta} {valor}: {len(registros) - len(quedan)} registros omitidos por Item Category.")
        registros = quedan
    else:
        registros = [{columna_buscada: valor, "Process status": "NO CREADO"}]

    async def detallar(registro):
        item = registro.get("item")
        if item:
            try:
                async with turnos:
                    detalles = await leer_resumen_imagenes(sesion, item)
            except Exception as error:
                print(f"Error ID {item}: {error}")
            else:
                print(f"ID {item}: {len(detalles)} ítems detallados.")
                return [{**registro, **detalle} for detalle in detalles]
        elif registro.get("Process status") != "NO CREADO":
            print(f"Aviso {registro.get('Statement number') or valor}: registro sin enlace de detalle.")
        return [registro]

    return [fila for filas in await asyncio.gather(*map(detallar, registros)) for fila in filas]


async def main_lectura():
    parser = argparse.ArgumentParser(description="Lee los registros de cada statement o BTS.")
    parser.add_argument("--tipo", choices=TIPOS_BUSQUEDA, default="statement",
                        help="Buscar por statement (por defecto) o por código de BTS.")
    parser.add_argument("--entrada", type=Path, default=None,
                        help="TXT con un valor por línea (por defecto statements.txt o bts.txt).")
    parser.add_argument("--omitir", nargs="*", default=[], metavar="PALABRA",
                        help="Omite los registros cuyo Item Category contenga alguna de estas palabras.")
    parser.add_argument("--salida", type=Path, default=BASE / "resultados")
    parser.add_argument("--perfil", type=Path, default=BASE / "perfil_navegador")
    args = parser.parse_args()
    etiqueta = TIPOS_BUSQUEDA[args.tipo][2]
    if args.entrada is None:
        args.entrada = archivo_entrada(args.tipo)
    valores = valores_unicos(args.entrada.read_text(encoding="utf-8-sig")
                             if args.entrada.is_file() else input(f"{etiqueta} a buscar: "))
    if not valores:
        print(f"No hay valores de {etiqueta} para consultar.")
        return
    args.salida.mkdir(parents=True, exist_ok=True)
    salida = args.salida / "registros.csv"
    cantidad = 0
    async with async_playwright() as playwright:
        context = await playwright.chromium.launch_persistent_context(
            user_data_dir=args.perfil,
            headless=False,
        )
        try:
            page = context.pages[0] if context.pages else await context.new_page()
            await iniciar_sesion_lectura(page)
            formulario = await descargar(context.request, PLAN_URL)
            with salida.open("w", newline="", encoding="utf-8-sig") as archivo:
                csv_salida = csv.DictWriter(archivo, fieldnames=COLUMNAS, delimiter=";")
                csv_salida.writeheader()
                turnos = asyncio.Semaphore(PARALELO)
                tareas = [asyncio.create_task(consultar(context.request, valor, args, formulario, turnos))
                          for valor in valores]
                try:
                    for tarea in tareas:  # se escribe en el orden pedido, aunque terminen en otro
                        while not tarea.done():
                            revisar_cancelacion()
                            await asyncio.wait({tarea}, timeout=0.5)
                        filas = await tarea
                        csv_salida.writerows(filas)
                        cantidad += len(filas)
                        archivo.flush()
                finally:  # al cancelar, que ninguna siga usando el navegador que se cierra
                    for tarea in tareas:
                        tarea.cancel()
                    await asyncio.gather(*tareas, return_exceptions=True)
        finally:
            await context.close()
    print(f"{cantidad} registros guardados en {salida}")


# ======================================================================
# Checklist por statement
# ======================================================================

# ==========================================
# CONFIGURACION
# ==========================================


CK_PERFIL = "perfil_navegador"
CK_ENTRADA = Path("statements.txt")
CARPETA = Path("resultados_checklist")
OMITIR_ITEMS = []
CON_COLORES = False
TAGS = leer_tags(PREDETERMINADOS)

SALIDA = CARPETA / "resumen.csv"
SALIDA_ITEMS = CARPETA / "detalle_items.csv"
SALIDA_IMAGENES = CARPETA / "detalle_imagenes.csv"

CK_COLUMNAS = [
    "Statement number",
    "BTS",
    "Item Category",
    "Description",
    "ID",
    "Tag",
    "Imagenes cargadas",
    "Imagenes esperadas",
    "Imagenes faltantes",
    "Cumplimiento (%)"
]

COLUMNAS_ITEMS = [
    "ID",
    "Statement number",
    "ID item",
    "Nombre item",
    "Tag",
    "Cargadas",
    "Esperadas",
    "Faltantes"
]


# Las etiquetas se infieren del HTML estudiado; la clase original se conserva.
ESTADOS_IMAGEN = {
    "imgstatus0": "Pendiente de aprobacion",
    "imgstatus1": "Aprobada",
    "imgstatus2": "Rechazada",
}
COLUMNAS_REVISION = list(CONTEOS_IMAGEN.values()) + ["Imagenes estado desconocido"]
CK_COLUMNAS += list(CONTEOS_ITEM.values()) + ["Items estado desconocido"] + COLUMNAS_REVISION
COLUMNAS_ITEMS += [
    "Clase estado item", "Estado item (interpretado)",
    *COLUMNAS_REVISION,
    "Imagenes en HTML", "Conteo coincide con Total images",
    "Color icono", "Color icono antes", "Color titulo", "Fondo encabezado",
    "Colores calculados JSON", "CSS cargado", "Observaciones",
]
COLUMNAS_IMAGENES = [
    "ID", "Statement number", "ID item", "Nombre item", "ID imagen",
    "Tag", "Clase estado imagen", "Clases imagen", "Estado imagen",
    "Aprobacion activa", "Rechazo activo", "Observacion",
]


# ==========================================
# CARGAR STATEMENTS
# ==========================================

def cargar_statements():
    if CK_ENTRADA.exists():
        datos = [
            x.strip()
            for x in CK_ENTRADA.read_text(
                encoding="utf-8"
            ).splitlines()
            if x.strip()
        ]
        if datos:
            return list(dict.fromkeys(datos))

    dato = input("Statement a buscar: ").strip()
    return [dato] if dato else []


# ==========================================
# AUTENTICACION
# ==========================================

def ck_iniciar_sesion(page):
    page.goto(
        PLAN_URL,
        wait_until="domcontentloaded",
        timeout=60000
    )

    if "/login" in page.url.lower():
        esperar_al_usuario("Inicia sesion y resuelve el CAPTCHA; cuando termines, presiona ENTER.")

        page.goto(
            PLAN_URL,
            wait_until="domcontentloaded"
        )

    page.locator("form#w0 input#name").wait_for(
        state="visible",
        timeout=15000
    )

    print("Sesion lista.")


# ==========================================
# BUSCAR STATEMENT
# ==========================================

def buscar_statement(page, statement):
    print(f"\nBuscando: {statement}")

    # Regresar al formulario de busqueda
    page.goto(
        PLAN_URL,
        wait_until="domcontentloaded"
    )

    page.locator("form#w0 input#name").fill(statement)

    with page.expect_navigation(
        wait_until="domcontentloaded"
    ):
        page.locator(
            'form#w0 button[type="submit"]'
        ).click()

    # Confirmar el filtro aplicado
    query = parse_qs(urlparse(page.url).query)
    valor = query.get("name", [""])[0]

    if valor != statement:
        raise RuntimeError(
            f"Busqueda inesperada: {valor}"
        )

    page.locator(
        "table.table-striped.table-bordered"
    ).wait_for(state="visible")

    print("Busqueda completada.")


# ==========================================
# EXTRAER REGISTROS E IDS
# ==========================================

def ck_extraer_registros(documento):
    tabla = documento.css("table.table-striped.table-bordered").first
    if tabla is None:
        raise RuntimeError("No se encontró la tabla de registros.")
    posiciones = {
        " ".join(titulo.get_all_text(separator=" ").split()).casefold(): i
        for i, titulo in enumerate(tabla.css("thead tr th"))
    }
    faltantes = [col for col in CK_COLUMNAS[:4] if col.casefold() not in posiciones]
    if faltantes:
        raise RuntimeError("Columnas no encontradas: " + ", ".join(faltantes))
    indices = [posiciones[col.casefold()] for col in CK_COLUMNAS[:4]]
    registros = []
    for fila in tabla.css("tbody tr"):
        celdas = fila.xpath("./td | ./th")
        if len(celdas) <= max(indices):
            continue
        valores = [celdas[i].get_all_text(separator="").strip() for i in indices]
        if "NO COMPLETAR" in " ".join(valores[3].split()).upper():
            print(f"Omitido {valores[0]}: descripcion contiene NO COMPLETAR.")
            continue
        enlace = fila.css(f'a[href*="{RUTA_DETALLE}?"]').first
        if enlace is None:
            print("Registro sin enlace de imagenes.")
            continue
        url = urljoin(documento.url, enlace.attrib["href"])
        destino = urlparse(url)
        item = parse_qs(destino.query).get("id", [""])[0]
        if (destino.netloc != urlparse(PORTAL).netloc
                or destino.path != RUTA_DETALLE
                or not re.fullmatch(r"[0-9]+", item)):
            continue
        registros.append({**dict(zip(CK_COLUMNAS[:4], valores)), "ID": item, "URL": url})
    return registros


def ck_obtener_todos_registros(page):
    unicos = {}
    visitadas = set()
    while page.url not in visitadas:
        if "/login" in page.url.lower():
            raise RuntimeError("Sesion expirada.")
        revisar_cancelacion()
        visitadas.add(page.url)
        page.locator("table.table-striped.table-bordered").wait_for(state="visible")
        documento = Selector(page.content(), url=page.url)
        nuevos = ck_extraer_registros(documento)
        unicos.update((registro["ID"], registro) for registro in nuevos)
        print(f"Pagina {len(visitadas)}: {len(nuevos)} registros")
        siguiente = documento.css("ul.pagination li.next:not(.disabled) a").first
        href = siguiente.attrib.get("href") if siguiente is not None else None
        if not href:
            return list(unicos.values())
        siguiente_url = urljoin(page.url, href)
        if siguiente_url in visitadas:
            break
        page.goto(siguiente_url, wait_until="domcontentloaded", timeout=60000)
    raise RuntimeError("La paginacion volvio a una pagina ya consultada.")


# ==========================================
# EXTRAER TOTAL IMAGES
# ==========================================

ESTADOS = {
    "itemstatus-0": "Sin imágenes (observado en este archivo)",
    "itemstatus-1": "Pendiente de aprobación",
    "itemstatus-2": "Con imágenes rechazadas / observaciones",
    "itemstatus-3": "Imágenes aprobadas",
}


def extraer_estados(page):
    page.locator("#accordion .panel.item").first.wait_for(state="attached")
    datos = page.locator("#accordion .panel.item").evaluate_all(r"""panels => {
        const texto = el => el?.textContent.trim() ?? '';
        const estilo = (el, pseudo = null) => {
            if (!el) return null;
            const s = getComputedStyle(el, pseudo);
            return {
                color: s.color, fondo: s.backgroundColor,
                borde: s.borderTopColor, imagen_fondo: s.backgroundImage
            };
        };
        return panels.map(panel => {
            const contador = panel.querySelector('.upload-act');
            const total = texto(contador).match(/Total\s+images\s*:\s*(\d+)\s*\/\s*(\d+)/i);
            if (!total) throw new Error('Total images no reconocido: ' + texto(contador));
            const clases = [...panel.classList].filter(c => /^itemstatus-\d+$/.test(c));
            if (clases.length !== 1) throw new Error('Clase de estado ambigua: ' + panel.className);
            const icono = panel.querySelector('.glyphicon-menu-down');
            return {
                id_item: contador.querySelector('[id^="ti-"]')?.id.slice(3) ?? null,
                nombre: texto(panel.querySelector('.panel-title a')),
                clase: clases[0],
                cargadas: Number(total[1]), esperadas: Number(total[2]),
                colores: {
                    panel: estilo(panel),
                    encabezado: estilo(panel.querySelector('.panel-heading')),
                    titulo: estilo(panel.querySelector('.panel-title a')),
                    icono: estilo(icono), icono_antes: estilo(icono, '::before')
                },
                imagenes: [...panel.querySelectorAll('.image-a')].map(im => ({
                    id: im.id,
                    clases: [...im.classList],
                    estado: [...im.classList].find(c => /^imgstatus-?\d+$/.test(c)) ?? null,
                    aprobacion_activa: !!im.querySelector('.icon-like.active'),
                    rechazo_activo: !!im.querySelector('.icon-dislike.active'),
                    nota: im.getAttribute('img-note') ?? ''
                }))
            };
        });
    }""")
    for item in datos:
        # Interpretación del archivo estudiado; conservar siempre la clase original.
        item["estado_interpretado"] = ESTADOS.get(item["clase"], "Desconocido")
        item["faltantes"] = max(item["esperadas"] - item["cargadas"], 0)
    return datos


def filtrar_items(items, textos):
    filtros = [" ".join(texto.casefold().split()) for texto in textos if texto.strip()]
    incluidos = []
    for item in items:
        nombre = " ".join(item["nombre"].casefold().split())
        if any(texto in nombre for texto in filtros):
            print(f"Item omitido del conteo: {item['nombre']}")
        else:
            incluidos.append(item)
    return incluidos


def omitir_descarga_de_imagenes(route):
    if route.request.resource_type == "image":
        route.abort()
    else:
        route.fallback()


def leer_estados_http(sesion, url):
    respuesta = sesion.get(url, timeout=60000)
    try:
        if "/login" in respuesta.url.lower():
            raise RuntimeError("Sesion expirada.")
        if not respuesta.ok:
            raise RuntimeError(f"El portal respondio HTTP {respuesta.status}.")
        documento = Selector(respuesta.body(), url=respuesta.url)
    finally:
        respuesta.dispose()
    paneles = documento.css("#accordion .panel.item")
    if not paneles:
        raise RuntimeError("No se encontraron los items en el HTML de detalle.")
    datos = []
    for panel in paneles:
        contador = panel.css(".upload-act").first
        texto = contador.get_all_text(separator=" ") if contador is not None else ""
        total = re.search(r"Total\s+images\s*:\s*(\d+)\s*/\s*(\d+)", texto, re.I)
        if not total:
            raise RuntimeError(f"Total images no reconocido: {texto}")
        clases = [c for c in panel.attrib.get("class", "").split()
                  if re.fullmatch(r"itemstatus-\d+", c)]
        if len(clases) != 1:
            raise RuntimeError("Clase de estado ambigua: " + panel.attrib.get("class", ""))
        cargadas, esperadas = map(int, total.groups())
        identificador = contador.css('[id^="ti-"]').first
        titulo = panel.css(".panel-title a").first
        imagenes = []
        for imagen in panel.css(".image-a"):
            clases_imagen = imagen.attrib.get("class", "").split()
            imagenes.append({
                "id": imagen.attrib.get("id", ""), "clases": clases_imagen,
                "estado": next((c for c in clases_imagen if re.fullmatch(r"imgstatus-?\d+", c)), None),
                "aprobacion_activa": bool(imagen.css(".icon-like.active")),
                "rechazo_activo": bool(imagen.css(".icon-dislike.active")),
                "nota": imagen.attrib.get("img-note", ""),
            })
        datos.append({
            "id_item": identificador.attrib["id"][3:] if identificador is not None else None,
            "nombre": titulo.get_all_text(separator="").strip() if titulo is not None else "",
            "clase": clases[0], "estado_interpretado": ESTADOS.get(clases[0], "Desconocido"),
            "cargadas": cargadas, "esperadas": esperadas,
            "faltantes": max(esperadas - cargadas, 0), "imagenes": imagenes,
            "colores": dict.fromkeys(("panel", "encabezado", "titulo", "icono", "icono_antes")),
        })
    return datos


def obtener_imagenes(sesion, registro, page=None):
    registro["Tag"] = tag_categoria(registro.get("Item Category", ""), TAGS)
    css_cargado = False
    if page is None:
        datos = leer_estados_http(sesion, registro["URL"])
    else:
        page.goto(registro["URL"], wait_until="load", timeout=60000)
        if "/login" in page.url.lower():
            raise RuntimeError("Sesion expirada.")
        css_cargado = page.evaluate("""() => {
            const links = [...document.querySelectorAll('link[rel~="stylesheet"]')];
            return links.length > 0 && links.every(link => !!link.sheet);
        }""")
        if not css_cargado:
            print(f"Aviso ID {registro['ID']}: CSS incompleto; colores sin verificar.")
        datos = extraer_estados(page)
    items = filtrar_items(datos, OMITIR_ITEMS)
    detalle = []
    imagenes = []
    for item in items:
        conteos = Counter(im["estado"] for im in item["imagenes"])
        revision = {
            columna: conteos[clase] for clase, columna in CONTEOS_IMAGEN.items()
        }
        revision["Imagenes estado desconocido"] = sum(
            cantidad for clase, cantidad in conteos.items()
            if clase not in ESTADOS_IMAGEN
        )
        base = {
            "ID": registro["ID"], "Statement number": registro["Statement number"],
            "ID item": item["id_item"], "Nombre item": item["nombre"],
            "Tag": registro["Tag"],
        }
        for im in item["imagenes"]:
            imagenes.append({
                **base,
                "ID imagen": im["id"].removeprefix("item-image-"),
                "Clase estado imagen": im["estado"],
                "Clases imagen": " ".join(im["clases"]),
                "Estado imagen": ESTADOS_IMAGEN.get(im["estado"], "Desconocido"),
                "Aprobacion activa": im["aprobacion_activa"],
                "Rechazo activo": im["rechazo_activo"],
                "Observacion": im["nota"],
            })
        colores = item["colores"]
        coincide = len(item["imagenes"]) == item["cargadas"]
        if not coincide:
            print(f"Aviso item {item['id_item']}: Total images difiere del HTML; "
                  "los conteos de revision solo incluyen las imagenes presentes.")
        detalle.append({
            **base,
            "Cargadas": item["cargadas"], "Esperadas": item["esperadas"],
            "Faltantes": item["faltantes"],
            "Clase estado item": item["clase"],
            "Estado item (interpretado)": item["estado_interpretado"],
            **revision,
            "Imagenes en HTML": len(item["imagenes"]),
            "Conteo coincide con Total images": coincide,
            "Color icono": (colores["icono"] or {}).get("color", ""),
            "Color icono antes": (colores["icono_antes"] or {}).get("color", ""),
            "Color titulo": (colores["titulo"] or {}).get("color", ""),
            "Fondo encabezado": (colores["encabezado"] or {}).get("fondo", ""),
            "Colores calculados JSON": json.dumps(colores, ensure_ascii=False),
            "CSS cargado": css_cargado,
            "Observaciones": " | ".join(
                f"{im['id']}: {im['nota']}" for im in item["imagenes"] if im["nota"]
            ),
        })

    cargadas = sum(item["Cargadas"] for item in detalle)
    esperadas = sum(item["Esperadas"] for item in detalle)
    registro["Imagenes cargadas"] = cargadas
    registro["Imagenes esperadas"] = esperadas
    # Un excedente en un item no cubre las imagenes faltantes de otro.
    registro["Imagenes faltantes"] = sum(item["Faltantes"] for item in detalle)
    registro["Cumplimiento (%)"] = round(cargadas / esperadas * 100, 2) if esperadas else 0
    estados = Counter(item["clase"] for item in items)
    for clase, columna in CONTEOS_ITEM.items():
        registro[columna] = estados[clase]
    registro["Items estado desconocido"] = sum(
        n for clase, n in estados.items() if clase not in CONTEOS_ITEM
    )
    for columna in COLUMNAS_REVISION:
        registro[columna] = sum(item[columna] for item in detalle)
    print(f"ID {registro['ID']}: {registro['Tag']} {cargadas}/{esperadas} ({registro['Cumplimiento (%)']:.0f}%); "
          f"aprobadas: {registro['Imagenes aprobadas']}, "
          f"pendientes: {registro['Imagenes pendientes']}, "
          f"rechazadas: {registro['Imagenes rechazadas']}")
    return detalle, imagenes


# ==========================================
# GUARDAR CSV
# ==========================================

def ck_guardar_csv(ruta, columnas, datos, anexar=False):
    CARPETA.mkdir(
        parents=True,
        exist_ok=True
    )

    with ruta.open(
        "a" if anexar else "w",
        newline="",
        encoding="utf-8-sig"
    ) as archivo:

        escritor = csv.DictWriter(
            archivo,
            fieldnames=columnas,
            delimiter=";",
            extrasaction="ignore"
        )

        if not anexar:
            escritor.writeheader()
        escritor.writerows(datos)


# ==========================================
# PROGRAMA PRINCIPAL
# ==========================================

def main_checklist(cargar_statements=cargar_statements, buscar_statement=buscar_statement):
    statements = cargar_statements()

    if not statements:
        print("No hay Statements.")
        return

    resumen = []
    procesados = set()

    with sync_playwright() as p:
        context = p.chromium.launch_persistent_context(
            user_data_dir=CK_PERFIL,
            headless=False,
            viewport={
                "width": 1600,
                "height": 900
            }
        )

        try:
            page = (
                context.pages[0]
                if context.pages
                else context.new_page()
            )

            ck_iniciar_sesion(page)

            detalle_page = context.new_page() if CON_COLORES else None
            if detalle_page is not None:
                detalle_page.route("**/*", omitir_descarga_de_imagenes)
            else:
                print("Modo HTTP: detalles sin descargar imagenes, scripts ni CSS.")
            ck_guardar_csv(SALIDA, CK_COLUMNAS, [])
            ck_guardar_csv(SALIDA_ITEMS, COLUMNAS_ITEMS, [])
            ck_guardar_csv(SALIDA_IMAGENES, COLUMNAS_IMAGENES, [])

            for statement in statements:
                revisar_cancelacion()
                try:
                    buscar_statement(page, statement)

                    registros = ck_obtener_todos_registros(page)

                    print(
                        f"Registros encontrados: {len(registros)}"
                    )

                    for registro in registros:
                        revisar_cancelacion()
                        id_registro = registro["ID"]

                        if id_registro in procesados:
                            continue

                        try:
                            items, imagenes = obtener_imagenes(
                                context.request,
                                registro,
                                page=detalle_page
                            )

                            ck_guardar_csv(SALIDA, CK_COLUMNAS, [registro], anexar=True)
                            ck_guardar_csv(SALIDA_ITEMS, COLUMNAS_ITEMS, items, anexar=True)
                            ck_guardar_csv(SALIDA_IMAGENES, COLUMNAS_IMAGENES, imagenes, anexar=True)
                            resumen.append(registro)
                            procesados.add(id_registro)

                        except Exception as error:
                            print(
                                f"Error ID {id_registro}: {error}"
                            )

                except Exception as error:
                    print(
                        f"Error Statement {statement}: {error}"
                    )

            print("\n========== RESUMEN ==========")

            cargadas = sum(
                r["Imagenes cargadas"]
                for r in resumen
            )

            esperadas = sum(
                r["Imagenes esperadas"]
                for r in resumen
            )

            faltantes = sum(r["Imagenes faltantes"] for r in resumen)

            print(f"Registros: {len(resumen)}")
            print(f"Imagenes cargadas: {cargadas}")
            print(f"Imagenes esperadas: {esperadas}")
            print(f"Imagenes faltantes: {faltantes}")
            for columna in COLUMNAS_REVISION:
                print(f"{columna}: {sum(r[columna] for r in resumen)}")

            if esperadas:
                print(
                    f"Cumplimiento: "
                    f"{cargadas / esperadas * 100:.2f}%"
                )

            print(f"\nArchivo principal: {SALIDA}")
            print(f"Detalle por item: {SALIDA_ITEMS}")
            print(f"Detalle por imagen: {SALIDA_IMAGENES}")

        finally:
            context.close()


# ======================================================================
# Checklist por BTS: busca por BTS en lugar de Statement number
# ======================================================================

CK_ENTRADA_BTS = Path("bts.txt")


def cargar_bts():
    if CK_ENTRADA.exists():
        datos = [x.strip() for x in CK_ENTRADA.read_text(encoding="utf-8").splitlines() if x.strip()]
        if datos:
            return list(dict.fromkeys(datos))
    dato = input("BTS a buscar: ").strip()
    return [dato] if dato else []


def elegir_campo(campos):
    """Primer campo visible del formulario cuyo name/id/placeholder menciona BTS."""
    for campo in campos:
        if campo.get("tipo") == "hidden" or not campo.get("nombre"):
            continue
        texto = " ".join(str(campo.get(clave) or "") for clave in ("nombre", "id", "placeholder"))
        if re.search(r"bts", texto, re.I):
            return campo
    raise RuntimeError("No se encontro el campo de BTS en el formulario de busqueda.")


def campo_bts(page):
    campos = page.evaluate("""() => [...document.querySelectorAll('form#w0 input, form#w0 select')]
        .map(el => ({
            nombre: el.name, id: el.id, placeholder: el.placeholder || '',
            tipo: el.type, etiqueta: el.tagName.toLowerCase()
        }))""")
    return elegir_campo(campos)


def buscar_bts(page, bts):
    print(f"\nBuscando BTS: {bts}")

    page.goto(PLAN_URL, wait_until="domcontentloaded")
    page.locator("form#w0 input#name").wait_for(state="visible", timeout=15000)

    campo = campo_bts(page)
    control = page.locator(f'form#w0 [name="{campo["nombre"]}"]')

    if campo["etiqueta"] == "select":
        control.select_option(label=bts)
    else:
        control.fill(bts)

    with page.expect_navigation(wait_until="domcontentloaded"):
        page.locator('form#w0 button[type="submit"]').click()

    # Un select envia el id de la opcion, no el texto: solo se verifica el texto libre.
    valor = parse_qs(urlparse(page.url).query).get(campo["nombre"], [""])[0]
    if campo["etiqueta"] != "select" and valor != bts:
        raise RuntimeError(f"Busqueda inesperada: {valor}")

    page.locator("table.table-striped.table-bordered").wait_for(state="visible")
    print("Busqueda completada.")


def comando_checklist(por_bts=False):
    """Lee las opciones de la consola y corre el checklist, por statement o por BTS."""
    global TAGS, CON_COLORES, CK_ENTRADA, CARPETA, CK_PERFIL, OMITIR_ITEMS
    global SALIDA, SALIDA_ITEMS, SALIDA_IMAGENES
    parser = argparse.ArgumentParser(description="Consulta por BTS en el portal" if por_bts
                                     else "Consulta de statements")
    parser.add_argument("--entrada", type=Path, default=CK_ENTRADA_BTS if por_bts else CK_ENTRADA)
    parser.add_argument("--salida", type=Path, default=CARPETA)
    parser.add_argument("--perfil", default=CK_PERFIL)
    parser.add_argument("--omitir-items", type=Path, help="TXT con textos de nombres de items a excluir, uno por linea")
    parser.add_argument("--con-colores", action="store_true", help="Renderizar detalles para exportar colores CSS (mas lento)")
    parser.add_argument("--tags", type=Path, default=Path(__file__).resolve().parent / "categorias_tags.txt", help="TXT con Categoria=Tag por linea")
    args = parser.parse_args()
    try:
        TAGS = leer_tags(args.tags.read_text(encoding="utf-8-sig") if args.tags.exists() else PREDETERMINADOS)
    except (OSError, UnicodeError, ValueError) as error:
        parser.error(str(error))
    CON_COLORES = args.con_colores
    CK_ENTRADA, CARPETA, CK_PERFIL = args.entrada, args.salida, args.perfil
    if args.omitir_items:
        OMITIR_ITEMS = args.omitir_items.read_text(encoding="utf-8-sig").splitlines()
    SALIDA = CARPETA / "resumen.csv"
    SALIDA_ITEMS = CARPETA / "detalle_items.csv"
    SALIDA_IMAGENES = CARPETA / "detalle_imagenes.csv"
    if por_bts:
        main_checklist(cargar_bts, buscar_bts)
    else:
        main_checklist()


# ======================================================================
# Comandos: python portal_web.py <comando> [opciones]
# ======================================================================

COMANDOS = {
    "crear": main_crear,
    "actualizar": main_actualizar,
    "partner": main_partner,
    "desactivar": main_desactivar,
    "verificar": main_verificar,
    "lectura": lambda: asyncio.run(main_lectura()),
    "checklist": comando_checklist,
    "checklist-bts": lambda: comando_checklist(por_bts=True),
}

if __name__ == "__main__":
    if len(sys.argv) < 2 or sys.argv[1] not in COMANDOS:
        sys.exit("Uso: python portal_web.py <comando> [opciones]\nComandos: " + ", ".join(COMANDOS))
    comando = sys.argv.pop(1)
    sys.argv[0] = f"{sys.argv[0]} {comando}"  # asi --help muestra el comando
    try:
        sys.exit(COMANDOS[comando]())
    except Cancelado:
        print("\nCancelado por el usuario.", flush=True)
        sys.exit(CODIGO_CANCELADO)
