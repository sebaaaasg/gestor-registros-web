# Gestor de registros en un portal web

Crea, actualiza, desactiva y consulta en lote los registros de un portal web que no ofrece una API.

> Versión pública. La dirección del portal no está incluida y los sitios, proveedores y registros son **ficticios**.

![Dashboard con datos ficticios](docs/dashboard.png)

## El problema

Cargar decenas de registros a mano en un formulario web es lento, y es fácil equivocarse de fila, duplicar un registro o dar por guardado algo que el portal rechazó.

## La solución

1. **Pegas una lista** en la ventana, un registro por línea. Se valida antes de empezar.
2. **Tú inicias sesión** y resuelves el CAPTCHA en el navegador que se abre. El programa no pide tu contraseña; la sesión queda en tu PC, en `perfil_navegador/`.
3. **Llena los formularios** y comprueba que cada campo quedó como se pidió.
4. **Consulta los registros** por HTTP, varios a la vez, y guarda un CSV.
5. **El dashboard** resume el avance por proveedor a partir de ese CSV.

## Cuidados al escribir en el portal

- Por defecto **solo llena**: el envío del formulario queda bloqueado hasta que eliges guardar.
- Antes de crear, busca si el registro ya existe y, si es así, lo omite.
- Si un nombre coincide con varias opciones, se detiene y avisa; no adivina.
- Después de guardar, comprueba que el portal lo aceptó.
- Cancelar espera a un punto seguro, nunca a mitad de un guardado.

## Cómo probarlo

Requiere Windows 10 u 11 y Python 3.10 o superior (probado con 3.15).

```
pip install -r requirements.txt
python -m playwright install chromium
```

**Sin portal:**

- Abre `dashboard.html` en el navegador y arrastra `ejemplos/registros.csv`.
- Corre las pruebas, que usan un portal simulado: `python test_gestor.py` y `python test_cancelar.py`.
- Abre la ventana con `Abrir_Gestor.bat`. Se ve completa, pero las tareas necesitan un portal.

**Con tu portal:** copia `config.ejemplo.json` como `config.json` y edítalo:

| Clave | Qué es |
|---|---|
| `portal` | Dirección base de los registros, sin `/index` |
| `formulario` | Prefijo de los `id` de los campos: `registro` para `#registro-name` |
| `detalle` | Última parte de la dirección de la página de imágenes |

El código espera un portal con los mismos campos y tablas; con otro distinto hay que adaptar `portal_web.py`. Al crear, se adjunta el único archivo que haya en `ArchivoCargar/`.

## Archivos

| Archivo | Función |
|---|---|
| `gestor.py`, `gestor.html` | Ventana y tareas |
| `portal_web.py` | Todo lo que habla con el portal; también se usa por consola |
| `dashboard.html` | Resumen de uno o varios CSV, sin servidor |
| `test_gestor.py`, `test_cancelar.py` | Pruebas |

## Privacidad

`.gitignore` deja fuera `config.json`, el perfil del navegador (guarda la sesión), las listas y los resultados. No los subas a mano.

## Limitaciones

- Solo funciona en Windows.
- Si el portal cambia su HTML, hay que ajustar los selectores.
- Úsalo solo en portales donde tengas permiso.

## Tecnologías

Python, Playwright, Scrapling, pywebview, HTML y JavaScript. Desarrollado con ayuda de Claude.
