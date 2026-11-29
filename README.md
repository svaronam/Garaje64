# Garaje64

Gestor de colección de coches diecast a escala 1:64 (Hot Wheels, Matchbox, Mini GT, Kaido House, Pop Race, Tarmac Works…) autoalojado en una Raspberry Pi, con app Android. Catálogo propio, escáner por foto con IA y la colección tasada a diario como una cartera de acciones con precios de Wallapop, Vinted y eBay (anuncios por nombre y por imagen, y ventas cerradas en la UE).

<p>
<img src="docs/garaje64-cartera.webp" width="200" alt="Cartera: valor de la colección y gráfico de 3 meses">
<img src="docs/garaje64-filtro.webp" width="200" alt="Gráfico filtrado por marcas, consultando un día concreto">
<img src="docs/garaje64-posiciones.webp" width="200" alt="Posiciones con minigráfico y variación">
<img src="docs/garaje64-detalle.webp" width="200" alt="Detalle de una pieza con su histórico y la última tasación">
</p>

<sub>Capturas con datos de prueba.</sub>

## Arquitectura
- **Servidor** (`servidor/`): Python 3 solo con la librería estándar (`http.server`, `sqlite3`, `urllib`), sin dependencias. Panel web móvil en un único HTML con JavaScript sin frameworks y gráficos SVG propios. Servicio de systemd en la Pi, acceso por Tailscale.
- **App** (`app/`): Android en Kotlin. Un WebView sobre el panel con puente nativo para cámara, compartir imagen/texto y cambiar de servidor. Se compila en GitHub Actions.
- **Datos**: SQLite con la colección, el catálogo, las cotizaciones y una foto diaria de la cartera (base del histórico).

## Qué hace
- **Garaje**: tu colección con foto, marca, año, serie, color, formato (blister o caja), cantidad, etiquetas (TH, STH, RLC, Premium, Elite 64…), precio pagado y valor estimado. Filtros por marca, año, serie y etiqueta; vista cuadrícula o lista.
- **Wishlist**: lo que te falta, con botón «¡Lo tengo!» para pasarlo al garaje. Se comparte como imagen o texto (WhatsApp, etc.).
- **Catálogo propio**: solo los modelos que subes tú. Cada coche que añades al garaje o a la wishlist (a mano o con el escáner) entra en tu catálogo con su foto, y también puedes crear modelos con «+ Modelo nuevo». Cada modelo indica si ya lo tienes (y cuántos) o si está en tu wishlist. La importación desde las wikis de Hot Wheels y Matchbox está desactivada (`catalogo_wikis` en `config.json`).
- **Escáner**: foto → Gemini identifica el coche (de cualquier marca) → te propone coincidencias de tu catálogo para añadirlo con un toque, o lo añades tal cual y queda guardado.
- **Varias fotos por pieza** (hasta 12: frontal, trasera, base…), desde el escáner o la ficha. La ★ es la principal: portada de la pieza y de tu catálogo, la que usa la búsqueda por imagen de eBay y **la única que se envía a Gemini** (cada imagen extra gastaría más tokens). Tocando otra miniatura cambias la principal y puedes volver a identificar con ella.
- **Exportar…** (Cartera o Ajustes), con tres opciones:
  - **CSV** de una tabla (stock, wishlist, histórico o tasaciones), listo para Excel en español (`;`, coma decimal, fechas dd/mm/aaaa, UTF-8 con BOM) y para Google Sheets o scripts.
  - **Copia de seguridad** en JSON.
  - **Excel completo**: un `.xlsx` con el resumen de métricas y el desglose por marca, serie y año; todo el stock con fórmulas (coste, valor, ganancia y %), filtros y fila de totales; la wishlist; el histórico diario total y por marca; las tasaciones de los últimos 90 días; y los parámetros de configuración (sin claves). Se genera en la Pi sin librerías externas; en la app se guarda en Descargas/Garaje64.
- **Repetidos y venta**: duplicados y piezas marcadas en venta, con precio de venta y botón para copiar un texto de anuncio para Wallapop.
- **Cartera** (v0.2.x): la colección tasada como una cartera de acciones. Valor total, variación del día y del periodo, gráfico 7D/1M/3M/1A/Todo (desliza el dedo para ver cada día), filtro por una o varias marcas, ganancia frente a lo invertido y lista de posiciones con minigráfico (ordenable por valor, las que más suben o las que más bajan). Al tocar una pieza ves su propio gráfico y la última tasación. Debajo sigue el desglose por marca, año y serie.

## Cómo se tasa
- Cada día, a la hora de Ajustes (04:30 por defecto), el servidor busca cada pieza en **Wallapop**, **Vinted** y **eBay**. Vinted se consulta como visitante anónimo, sin usar ninguna cuenta.
- De eBay usa tres cosas, siempre solo de vendedores de la Unión Europea: los **anuncios en venta** buscados por nombre y **por la foto de la pieza** (API oficial; la búsqueda por imagen encuentra anuncios con títulos malos y aun así exige que el título se parezca al modelo), y las **ventas cerradas** de los últimos ~90 días (búsqueda «Artículos vendidos» de ebay.es, ya que la API pública no las da). Las ventas cerradas están **desactivadas por defecto**: eBay bloquea su lectura desde la Pi 3 (antibots). Queda pendiente probarlas con un navegador sin pantalla en una Pi 4.
- Una venta cerrada pesa el doble que un anuncio en la mediana (`peso_vendidos` en `config.json`), porque es lo que alguien pagó de verdad.
- Descarta lotes, packs, piezas de repuesto, **coches sueltos** («suelto», «loose», «sin blister», «ohne OVP», «sfuso»…; la colección es solo en blister o caja, `solo_embalado` en `config.json`) y precios fuera de lo normal. Si la pieza no es TH, STH o RLC, ignora esos anuncios (y al revés).
- Toma la mediana y la suaviza con el valor anterior (ajustable) para que un día raro no dispare el gráfico.
- Cada día guarda una foto de la colección, así que el histórico se mantiene aunque vendas o borres piezas. Las altas no cuentan como subida: la variación compara el valor de cada pieza consigo misma.
- Por pieza: «Tasar a diario: No» usa tu valor estimado fijo; «Búsqueda para tasar» sirve para afinar la búsqueda si la automática encuentra cosas que no son (pruébala con «Probar tasación»).
- Los anuncios de eBay (por nombre y por imagen) necesitan el App ID y el Cert ID de tu cuenta de desarrollador (los mismos de Wallapop Control). Las ventas cerradas no necesitan claves.
- Los anuncios suelen quedar algo por encima de lo que se paga de verdad; las ventas cerradas de eBay compensan ese sesgo.

## Servidor (homelab2)
Solo usa Python 3 de serie, no hace falta `pip install`.

```bash
# Copia la carpeta "servidor" a la Pi (p. ej. por la unidad de red B:) como ~/garaje64
cd ~/garaje64
bash instalar.sh
```
Panel: `http://homelab2:8796` (o la IP de Tailscale). Para probar antes en el PC: `python garaje64.py` y abre `http://localhost:8796`.

Después, en el panel: **Más → Ajustes**
1. Pega la API key de Gemini (la misma de OpoTest sirve).
2. En **Tasación diaria**, revisa las fuentes y la hora. Las claves de eBay se pueden poner más adelante.

Datos (fuera del repo, ver `.gitignore`): `datos/garaje64.db` (colección, catálogo, tasaciones e histórico diario), `datos/fotos/`, `datos/config.json`.

## APK
Carpeta `app`. Dos opciones:
- **GitHub Actions**: se compila sola al hacer push en `app/` (o lánzala a mano: Actions → «Compilar APK Garaje64»). La APK queda en los artefactos de la ejecución.
- **Android Studio**: abre la carpeta `app` y Build → Build APK.

La firma es fija (`app/app/garaje64.keystore`), así que cada versión nueva se instala encima sin desinstalar. Al abrirla pide la dirección del servidor; se cambia luego en Ajustes → Cambiar servidor.

