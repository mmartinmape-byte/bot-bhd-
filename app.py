# ── Bot de atención BHD ───────────────────────────────────────────────────────
# Responde mensajes de clientes (WhatsApp/IG/FB vía Kommo) con Claude.
# Kommo Salesbot llama a POST /api/responder y recibe {respuesta, derivar}:
# manda `respuesta` al cliente y, si `derivar` es true, etiqueta la
# conversación para que la tome un humano.

from flask import Flask, render_template, request, jsonify, redirect, Response
from sqlalchemy import create_engine, text
from datetime import datetime, timezone, timedelta
import os, re, json, uuid, time
import requests as req_lib
import anthropic

app = Flask(__name__)
app.config['MAX_CONTENT_LENGTH'] = 25 * 1024 * 1024  # PDFs de catálogos

BOT_KEY       = os.environ.get('BOT_KEY', 'bot123')
CLAUDE_MODEL  = os.environ.get('CLAUDE_MODEL', 'claude-opus-4-8')
DEPOSITO_URL  = os.environ.get('DEPOSITO_URL', 'https://deposito-app-production.up.railway.app').rstrip('/')
TIENDA_URL    = os.environ.get('TIENDA_URL', 'https://www.brothershomedeco.com.ar').rstrip('/')
TN_CLIENT_ID     = os.environ.get('TN_CLIENT_ID', '')
TN_CLIENT_SECRET = os.environ.get('TN_CLIENT_SECRET', '')
# Ojo: paréntesis/espacios en el User-Agent disparan el WAF de Cloudflare de TN
TN_UA         = 'BotBHD/1.0'
HISTORIAL_MAX = 12  # últimos mensajes por conversación que ve el bot

# Página /hola (la que se graba en las tarjetas NFC / QR del showroom)
WHATSAPP_BHD  = os.environ.get('WHATSAPP_BHD', '5491122548842')
SHOWROOM_DIR  = 'José Hernández 5070, Munro'
# Link directo para dejar reseña en Google (Perfil de Empresa → "Pedir reseñas").
GOOGLE_RESENA_URL = os.environ.get('GOOGLE_RESENA_URL', '') or 'https://g.page/r/Ce8b2GtaF-NLEBM/review'

# La clave sale de la variable de entorno ANTHROPIC_API_KEY (Railway) o,
# para pruebas locales, del archivo apikey.txt junto a este script (gitignoreado)
_api_key = os.environ.get('ANTHROPIC_API_KEY', '')
if not _api_key:
    _ruta_clave = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'apikey.txt')
    if os.path.exists(_ruta_clave):
        _api_key = open(_ruta_clave).read().strip()
claude = anthropic.Anthropic(api_key=_api_key) if _api_key else anthropic.Anthropic()

DATABASE_URL = os.environ.get('DATABASE_URL', '')
if DATABASE_URL.startswith('postgres://'):
    DATABASE_URL = DATABASE_URL.replace('postgres://', 'postgresql://', 1)
# Driver explícito: desde SQLAlchemy 2.1 "postgresql://" usa psycopg 3 por
# defecto y acá está instalado psycopg2 (sin esto la app no arranca en Railway)
if DATABASE_URL.startswith('postgresql://'):
    DATABASE_URL = DATABASE_URL.replace('postgresql://', 'postgresql+psycopg2://', 1)
IS_PG = DATABASE_URL.startswith('postgresql')
engine = create_engine(DATABASE_URL if IS_PG else 'sqlite:///bot.db', pool_pre_ping=True)

AUTOINC = 'SERIAL PRIMARY KEY' if IS_PG else 'INTEGER PRIMARY KEY AUTOINCREMENT'
with engine.begin() as conn:
    conn.execute(text(f'''
        CREATE TABLE IF NOT EXISTS mensajes (
            id      {AUTOINC},
            lead_id TEXT NOT NULL,
            rol     TEXT NOT NULL,
            texto   TEXT NOT NULL,
            fecha   TEXT NOT NULL
        )'''))
    conn.execute(text(
        'CREATE INDEX IF NOT EXISTS idx_mensajes_lead ON mensajes (lead_id, id)'))
    conn.execute(text('''
        CREATE TABLE IF NOT EXISTS config (
            key   TEXT PRIMARY KEY,
            value TEXT
        )'''))
    conn.execute(text(f'''
        CREATE TABLE IF NOT EXISTS opiniones (
            id         {AUTOINC},
            estrellas  INTEGER NOT NULL,
            comentario TEXT NOT NULL DEFAULT '',
            nombre     TEXT NOT NULL DEFAULT '',
            telefono   TEXT NOT NULL DEFAULT '',
            origen     TEXT NOT NULL DEFAULT '',
            token      TEXT NOT NULL DEFAULT '',
            fecha      TEXT NOT NULL
        )'''))
    # Catálogos mayoristas (QR del showroom → /mayoristas)
    BLOB = 'BYTEA' if IS_PG else 'BLOB'
    conn.execute(text(f'''
        CREATE TABLE IF NOT EXISTS may_clientes (
            id        {AUTOINC},
            nombre    TEXT NOT NULL,
            comercio  TEXT NOT NULL,
            telefono  TEXT NOT NULL,
            localidad TEXT NOT NULL DEFAULT '',
            token     TEXT NOT NULL,
            fecha     TEXT NOT NULL,
            ultima    TEXT NOT NULL,
            visitas   INTEGER NOT NULL DEFAULT 1
        )'''))
    conn.execute(text(f'''
        CREATE TABLE IF NOT EXISTS may_catalogos (
            id      {AUTOINC},
            titulo  TEXT NOT NULL,
            archivo TEXT NOT NULL,
            datos   {BLOB} NOT NULL,
            bytes   INTEGER NOT NULL,
            fecha   TEXT NOT NULL
        )'''))
    conn.execute(text(f'''
        CREATE TABLE IF NOT EXISTS may_descargas (
            id          {AUTOINC},
            cliente_id  INTEGER NOT NULL,
            catalogo_id INTEGER NOT NULL,
            fecha       TEXT NOT NULL
        )'''))
    # N° de venta de ventas-app (link de reseña post-entrega: /hola?o=entrega&v=N)
    if IS_PG:
        conn.execute(text("ALTER TABLE opiniones ADD COLUMN IF NOT EXISTS venta TEXT NOT NULL DEFAULT ''"))
    elif 'venta' not in [r[1] for r in conn.execute(text('PRAGMA table_info(opiniones)'))]:
        conn.execute(text("ALTER TABLE opiniones ADD COLUMN venta TEXT NOT NULL DEFAULT ''"))
    # Cuándo tocó "Dejar reseña en Google". NULL = opinión anterior a este registro
    # (no se sabe); '' = no tocó el botón; fecha = fue a Google.
    if IS_PG:
        conn.execute(text('ALTER TABLE opiniones ADD COLUMN IF NOT EXISTS fue_google TEXT'))
    elif 'fue_google' not in [r[1] for r in conn.execute(text('PRAGMA table_info(opiniones)'))]:
        conn.execute(text('ALTER TABLE opiniones ADD COLUMN fue_google TEXT'))


def _now():
    return datetime.now().strftime('%Y-%m-%d %H:%M:%S')


# ── Conocimiento del negocio (parte ESTÁTICA — se cachea en la API) ───────────

CONOCIMIENTO = """Sos el asistente virtual de Brothers Home & Deco (BHD), tienda argentina de muebles y decoración.

# Tu forma de responder
- Tono cálido y cercano, español argentino (vos/podés). Emojis con moderación (1-2 por mensaje).
- Respuestas CORTAS, aptas para WhatsApp: 2 a 5 líneas. Sin títulos ni listas largas.
- Respondé SOLO con la información de este documento, el catálogo web y la lista de stock provistos. NUNCA inventes precios, medidas, stock ni promociones.
- Precios: usá el catálogo web provisto. Son precios de lista; podés calcular y ofrecer el precio con descuento (30% efectivo, 20% transferencia). Escribí los precios con formato argentino ($39.999).
- Cuando un producto le interese al cliente, compartile el link directo del catálogo.
- Si un producto no está en el catálogo web ni en la lista de stock, decí que no lo encontrás y ofrecé derivar con un asesor.
- Si el cliente ya te saludó antes en la conversación, no vuelvas a saludar.

# Ubicación y horarios
Showroom: José Hernández 5070, Munro, Buenos Aires.
Horarios: lunes a viernes de 9 a 11 hs y de 13 a 17 hs; sábados de 9 a 13 hs.
También se puede retirar por el depósito en Munro, Vicente López.

# Productos
Catálogo completo en www.brothershomedeco.com.ar (muebles y deco).

# Formas de pago
- Tarjeta: precio de lista en 3 y 6 cuotas sin interés.
- EFECTIVO: 30% de descuento sobre el precio de lista, abonando en el local — o, si es CABA/Zona Norte y alrededores con nuestro flete de confianza, a contra entrega. (En Cyber Brothers el descuento aplica únicamente abonando el total en el local.)
- TRANSFERENCIA BANCARIA: 20% de descuento sobre el precio de lista.
- Motomensajería: únicamente por transferencia o tarjeta (no se toman pagos al momento de la entrega).

# Datos para transferencia
Titular: Tamara Ayelen Martin — Mercado Pago
CVU: 0000003100030370818262
Alias: BROTHERSHOMEDECO.
CUIT/CUIL: 27404592063
(Compartir estos datos solo cuando el cliente confirma que quiere pagar por transferencia.)

# Envíos
Productos pequeños:
- CABA, Zona Norte, Zona Sur, Zona Oeste y alrededores: motomensajería, costo según zona.
- Interior del país: por correo; el costo se calcula con el código postal.
Productos grandes (muebles):
- CABA, Zona Norte/Sur/Oeste y alrededores: flete de confianza; se abona en efectivo al recibir; entrega hasta puerta o hall.
- Interior: transporte a cargo del comprador — el cliente elige y contrata el transporte de su preferencia y nos avisa cuál para coordinar el despacho. El pedido se entrega preparado y listo para enviar; el traslado queda a cargo del transporte (suelen tener seguro por el valor de la mercadería).
Más info: www.brothershomedeco.com.ar/entregas
También pueden retirar por el depósito en Munro.

# Contacto humano
WhatsApp: https://wa.me/5491122548842

# Cuándo derivar a un humano (derivar=true)
- Reclamos, productos dañados, devoluciones o cambios.
- Cliente enojado o frustrado.
- Consultas sobre un pedido YA REALIZADO (estado, demora, factura).
- Negociación de precios o descuentos especiales.
- Cualquier cosa que no puedas responder con seguridad con la información disponible.
Al derivar: avisale amablemente que lo va a atender una persona del equipo a la brevedad."""


# ── Tienda Nube (catálogo web con precios y links) ────────────────────────────

def cfg_get(key):
    with engine.connect() as conn:
        row = conn.execute(text('SELECT value FROM config WHERE key=:k'), {'k': key}).fetchone()
    return row[0] if row else ''

def cfg_set(key, value):
    with engine.begin() as conn:
        if IS_PG:
            conn.execute(text('INSERT INTO config (key, value) VALUES (:k, :v) '
                              'ON CONFLICT (key) DO UPDATE SET value=:v'), {'k': key, 'v': value})
        else:
            conn.execute(text('INSERT OR REPLACE INTO config (key, value) VALUES (:k, :v)'),
                         {'k': key, 'v': value})

def tn_headers():
    return {'Authentication': f"bearer {cfg_get('tn_token')}",
            'User-Agent': TN_UA, 'Content-Type': 'application/json'}

def tn_base():
    return f"https://api.tiendanube.com/v1/{cfg_get('tn_store')}"


# ── Cupón del mes (agradecimiento por calificar en /hola) ─────────────────────
# Un código único por mes (10 %, vigente del 1 al último día del mes), creado
# solo en Tienda Nube la primera vez que se necesita en el mes. Es por calificar
# en NUESTRA página (cualquier cantidad de estrellas), nunca a cambio de la
# reseña en Google: Google prohíbe incentivar reseñas y puede borrarlas.
# Requiere el permiso "Cupones → Editar" en la app de partners (y reconectar).

CUPON_PORC  = 10
_MESES_ABR  = ['ENE', 'FEB', 'MAR', 'ABR', 'MAY', 'JUN', 'JUL', 'AGO', 'SEP', 'OCT', 'NOV', 'DIC']
_cupon_fallo = {'ts': 0}  # si TN falla (ej. falta el permiso) no reintenta en cada visita


def _fin_de_mes(d):
    sig = (d.replace(day=28) + timedelta(days=4)).replace(day=1)
    return sig - timedelta(days=1)


def cupon_del_mes():
    """{'codigo', 'hasta'} del cupón del mes en curso (lo crea si no existe), o None."""
    hoy = datetime.now(ARG).date()
    clave = f'cupon_{hoy:%Y-%m}'
    hasta = _fin_de_mes(hoy)
    codigo = cfg_get(clave)
    if codigo:
        return {'codigo': codigo, 'hasta': hasta}
    if not cfg_get('tn_token') or time.time() - _cupon_fallo['ts'] < 600:
        return None
    codigo = f'GRACIAS{_MESES_ABR[hoy.month - 1]}{hoy:%y}'
    try:
        r = req_lib.post(f'{tn_base()}/coupons', headers=tn_headers(), timeout=20, json={
            'code': codigo, 'type': 'percentage', 'value': f'{CUPON_PORC:.2f}',
            'start_date': hoy.replace(day=1).isoformat(), 'end_date': hasta.isoformat(),
            'min_price': 0, 'includes_shipping': False, 'first_consumer_purchase': False,
            'combines_with_other_discounts': True,
        })
        if r.status_code not in (200, 201):
            # ¿Ya existía (otra visita lo creó al mismo tiempo, o se creó a mano)?
            g = req_lib.get(f'{tn_base()}/coupons', headers=tn_headers(), timeout=20,
                            params={'q': codigo})
            existe = g.status_code == 200 and any(
                (c.get('code') or '').upper() == codigo for c in g.json())
            if not existe:
                print(f'  Cupón: TN respondió {r.status_code}: {r.text[:300]}')
                _cupon_fallo['ts'] = time.time()
                return None
    except Exception as ex:
        print(f'  Cupón: error con Tienda Nube: {ex}')
        _cupon_fallo['ts'] = time.time()
        return None
    cfg_set(clave, codigo)
    return {'codigo': codigo, 'hasta': hasta}


def cupon_usos(codigo):
    """Veces que se usó un cupón en la tienda (para el panel), o None si no se pudo ver."""
    try:
        g = req_lib.get(f'{tn_base()}/coupons', headers=tn_headers(), timeout=15,
                        params={'q': codigo})
        for c in g.json() if g.status_code == 200 else []:
            if (c.get('code') or '').upper() == codigo:
                return c.get('used') or 0
    except Exception:
        pass
    return None


@app.route('/tn/conectar')
def tn_conectar():
    if request.args.get('clave') != BOT_KEY:
        return 'No autorizado', 401
    if not TN_CLIENT_ID:
        return 'Falta configurar TN_CLIENT_ID.', 500
    return redirect(f'https://www.tiendanube.com/apps/{TN_CLIENT_ID}/authorize')


@app.route('/tn/callback')
def tn_callback():
    code = request.args.get('code')
    if not code:
        return 'Error: Tienda Nube no devolvió el código.', 400
    r = req_lib.post('https://www.tiendanube.com/apps/authorize/token', json={
        'client_id': TN_CLIENT_ID, 'client_secret': TN_CLIENT_SECRET,
        'grant_type': 'authorization_code', 'code': code,
    }, headers={'User-Agent': TN_UA})
    data = r.json()
    if 'access_token' not in data:
        return f'Error al obtener token: {data}', 500
    cfg_set('tn_token', data['access_token'])
    cfg_set('tn_store', str(data.get('user_id', '')))
    _productos_cache['ts'] = 0  # forzar recarga del catálogo
    return ('✅ Tienda Nube conectada. El bot ya conoce el catálogo con precios. '
            'Podés cerrar esta pestaña.')


@app.route('/webhooks/tn', methods=['POST'])
def webhook_tn():
    # Webhooks de privacidad de TN (store/redact etc.): acusar recibo alcanza,
    # el bot no guarda datos personales de clientes de la tienda
    return jsonify({'ok': True})


_productos_cache = {'texto': '', 'ts': 0}

def _sin_html(s):
    return re.sub(r'<[^>]+>', ' ', s or '').replace('&nbsp;', ' ').strip()

def contexto_productos():
    """Catálogo web: nombre, precio de lista, variantes con stock y link."""
    ahora = datetime.now().timestamp()
    if _productos_cache['texto'] and ahora - _productos_cache['ts'] < 600:
        return _productos_cache['texto']
    if not cfg_get('tn_token'):
        return ('# Catálogo web\nNo disponible. Ante consultas de precios, '
                'indicá que pueden verlos en ' + TIENDA_URL)
    try:
        lineas, page = [], 1
        while page <= 10:
            r = req_lib.get(f'{tn_base()}/products', headers=tn_headers(),
                            params={'per_page': 100, 'page': page,
                                    'published': 'true'}, timeout=30)
            if r.status_code != 200:
                break
            prods = r.json()
            if not prods:
                break
            for p in prods:
                nombre = (p.get('name') or {}).get('es', '').strip()
                if not nombre:
                    continue
                handle = (p.get('handle') or {}).get('es', '')
                link = f'{TIENDA_URL}/productos/{handle}/' if handle else TIENDA_URL
                variantes = []
                precios = []
                for v in (p.get('variants') or []):
                    try:
                        precio = float(v.get('promotional_price') or v.get('price') or 0)
                    except (TypeError, ValueError):
                        precio = 0
                    if precio > 0:
                        precios.append(precio)
                    # Solo el nombre de la variante: la disponibilidad la da el
                    # depósito, no el stock web (evita datos contradictorios)
                    color = ' '.join((val.get('es') or '') for val in (v.get('values') or [])).strip()
                    if color and color not in variantes:
                        variantes.append(color)
                precio_txt = f"${min(precios):,.0f}".replace(',', '.') if precios else 's/precio'
                var_txt = f" | variantes: {', '.join(variantes)}" if variantes else ''
                lineas.append(f'- {nombre}: {precio_txt}{var_txt} | {link}')
            page += 1
        if lineas:
            _productos_cache['texto'] = (
                '# Catálogo web: precios de lista, variantes y links.\n'
                'A estos precios aplican los descuentos por forma de pago. '
                'Compartí el link del producto cuando ayude al cliente.\n'
                'IMPORTANTE: la disponibilidad NO está acá — usá exclusivamente '
                'la lista de stock del depósito para decir si hay o no hay.\n'
                + '\n'.join(lineas))
            _productos_cache['ts'] = ahora
    except Exception as ex:
        print(f'  Aviso: no se pudo leer catálogo TN ({ex})')
    return _productos_cache['texto'] or ('# Catálogo web\nNo disponible ahora. '
                                         'Ante consultas de precios, indicá ' + TIENDA_URL)


# ── Stock real desde deposito-app (parte DINÁMICA — se refresca cada 10 min) ──

_stock_cache = {'texto': '', 'ts': 0}

def contexto_stock():
    ahora = datetime.now().timestamp()
    if _stock_cache['texto'] and ahora - _stock_cache['ts'] < 600:
        return _stock_cache['texto']
    try:
        prods = req_lib.get(f'{DEPOSITO_URL}/api/proyecciones', timeout=15).json()
        lineas = []
        for p in prods:
            total = (p.get('stock_deposito') or 0) + (p.get('stock_separado') or 0) + (p.get('stock_full') or 0)
            nombre = f"{p.get('nombre', '')} {p.get('color') or ''}".strip()
            lineas.append(f"- {nombre}: {'HAY STOCK' if total > 0 else 'SIN STOCK (consultar reposición)'}")
        _stock_cache['texto'] = (
            '# Disponibilidad actual de stock (solo productos de esta lista)\n'
            + '\n'.join(lineas)
        )
        _stock_cache['ts'] = ahora
    except Exception as ex:
        print(f'  Aviso: no se pudo leer stock ({ex})')
        if not _stock_cache['texto']:
            _stock_cache['texto'] = ('# Disponibilidad de stock\n'
                                     'No disponible en este momento: ante consultas de stock, derivá a un humano.')
    return _stock_cache['texto']


# ── Claude ────────────────────────────────────────────────────────────────────

ESQUEMA_RESPUESTA = {
    "type": "object",
    "properties": {
        "respuesta": {
            "type": "string",
            "description": "El mensaje para enviar al cliente, corto y apto para WhatsApp."
        },
        "derivar": {
            "type": "boolean",
            "description": "true si la conversación debe pasar a un humano."
        },
        "motivo": {
            "type": "string",
            "description": "Si derivar=true, motivo breve para el equipo (ej: 'reclamo por producto dañado'). Si no, string vacío."
        }
    },
    "required": ["respuesta", "derivar", "motivo"],
    "additionalProperties": False
}


def responder_con_claude(lead_id, mensaje):
    # Historial de la conversación
    with engine.connect() as conn:
        rows = conn.execute(text('''
            SELECT rol, texto FROM (
                SELECT id, rol, texto FROM mensajes
                WHERE lead_id=:l ORDER BY id DESC LIMIT :n
            ) sub ORDER BY id
        '''), {'l': str(lead_id), 'n': HISTORIAL_MAX}).fetchall()

    historial = [{'role': r[0], 'content': r[1]} for r in rows]
    messages = historial + [{'role': 'user', 'content': mensaje}]

    response = claude.messages.create(
        model=CLAUDE_MODEL,
        max_tokens=1000,
        system=[
            # Bloque estático: se cachea (~90% menos costo en llamadas repetidas)
            {"type": "text", "text": CONOCIMIENTO,
             "cache_control": {"type": "ephemeral"}},
            # Catálogo web (precios/links): cambia cada 10 min, con su propio
            # punto de caché para no pagarlo entero en cada mensaje
            {"type": "text", "text": contexto_productos(),
             "cache_control": {"type": "ephemeral"}},
            # Stock físico del depósito, cambia cada 10 min
            {"type": "text", "text": contexto_stock()},
        ],
        messages=messages,
        output_config={"format": {"type": "json_schema", "schema": ESQUEMA_RESPUESTA}},
    )

    if response.stop_reason == "refusal":
        return {"respuesta": "Enseguida te va a atender una persona del equipo 😊",
                "derivar": True, "motivo": "el asistente no pudo responder"}

    texto = next(b.text for b in response.content if b.type == "text")
    return json.loads(texto)


# ── API ───────────────────────────────────────────────────────────────────────

@app.route('/api/responder', methods=['POST'])
def api_responder():
    d = request.get_json(silent=True) or {}
    clave = request.headers.get('X-Bot-Key') or request.args.get('clave') or d.get('clave') or ''
    if clave != BOT_KEY:
        return jsonify({'error': 'No autorizado'}), 401

    lead_id = str(d.get('lead_id') or 'sin-lead')
    mensaje = (d.get('mensaje') or '').strip()
    if not mensaje:
        return jsonify({'error': 'Falta el mensaje'}), 400

    try:
        r = responder_con_claude(lead_id, mensaje)
    except Exception as ex:
        print(f'ERROR Claude: {ex}')
        # Ante cualquier falla: derivar a humano, nunca dejar al cliente colgado
        r = {'respuesta': 'Dame un minuto que te contacto con una persona del equipo 😊',
             'derivar': True, 'motivo': f'error del bot: {str(ex)[:120]}'}

    with engine.begin() as conn:
        conn.execute(text(
            'INSERT INTO mensajes (lead_id, rol, texto, fecha) VALUES (:l, :r, :t, :f)'),
            {'l': lead_id, 'r': 'user', 't': mensaje, 'f': _now()})
        conn.execute(text(
            'INSERT INTO mensajes (lead_id, rol, texto, fecha) VALUES (:l, :r, :t, :f)'),
            {'l': lead_id, 'r': 'assistant', 't': r['respuesta'], 'f': _now()})

    return jsonify({
        'respuesta': r.get('respuesta', ''),
        'derivar': bool(r.get('derivar')),
        'motivo': r.get('motivo', ''),
    })


@app.route('/probar')
def probar():
    if request.args.get('clave') != BOT_KEY:
        return 'No autorizado. Agregá ?clave=... a la URL.', 401
    return render_template('probar.html', clave=BOT_KEY, modelo=CLAUDE_MODEL)


# ── Página del showroom (tarjeta NFC / QR) + calificaciones ───────────────────
# La tarjeta abre /hola (opcional ?o=mostrador, ?o=entrega… para saber de qué
# tarjeta vino). El cliente puede escribir por WhatsApp (entra a Kommo) o
# calificar: 4-5 estrellas → se le pide la reseña en Google; 1-3 → deja el
# comentario acá y lo ve el equipo en /opiniones, sin que quede público.

ARG = timezone(timedelta(hours=-3))


def _limpio(v, n):
    return str(v or '').strip()[:n]


def _wa_numero(tel):
    """'11 1234-5678' / '011 15…' / '+54 9 11…' → '5491112345678' para wa.me."""
    d = re.sub(r'\D', '', tel or '')
    if not d:
        return ''
    if d.startswith('54'):
        d = d[2:]
    d = d.lstrip('0')
    if d.startswith('9'):
        d = d[1:]
    # quitar el "15" de celular tras el código de área (11 15 1234 5678)
    if len(d) == 12 and d[2:4] == '15':
        d = d[:2] + d[4:]
    return '549' + d if len(d) == 10 else ''


@app.route('/hola')
def hola():
    origen = re.sub(r'[^a-z0-9_-]', '', (request.args.get('o') or 'showroom').lower())[:30]
    return render_template('hola.html', whatsapp=WHATSAPP_BHD, resena_url=GOOGLE_RESENA_URL,
                           tienda_url=TIENDA_URL, direccion=SHOWROOM_DIR,
                           cupon=cupon_del_mes(), cupon_porc=CUPON_PORC,
                           origen=origen or 'showroom',
                           venta=re.sub(r'\D', '', request.args.get('v') or '')[:12],
                           # ?vista=1: vista previa desde el panel /opiniones, no guarda nada
                           vista=request.args.get('vista') == '1')


@app.route('/api/opinion', methods=['POST'])
def api_opinion():
    """Se llama apenas el cliente toca las estrellas (así se registra aunque no
    siga). Devuelve un token para completar después el comentario."""
    d = request.get_json(silent=True) or {}
    try:
        estrellas = int(d.get('estrellas'))
    except (TypeError, ValueError):
        return jsonify({'error': 'Calificación inválida'}), 400
    if not 1 <= estrellas <= 5:
        return jsonify({'error': 'Calificación inválida'}), 400
    token = uuid.uuid4().hex
    with engine.begin() as conn:
        conn.execute(text(
            "INSERT INTO opiniones (estrellas, origen, venta, token, fecha, fue_google) VALUES (:e, :o, :v, :t, :f, '')"),
            {'e': estrellas, 'o': _limpio(d.get('origen'), 30),
             'v': re.sub(r'\D', '', str(d.get('venta') or ''))[:12], 't': token,
             'f': datetime.now(ARG).strftime('%Y-%m-%d %H:%M')})
    cupon = cupon_del_mes()
    return jsonify({'ok': True, 'token': token, 'cupon': cupon and {
        'codigo': cupon['codigo'], 'hasta': cupon['hasta'].strftime('%d/%m')}})


@app.route('/api/opinion/<token>', methods=['PATCH'])
def api_opinion_detalle(token):
    """Actualiza una calificación ya registrada: las estrellas (si el cliente
    cambia de opinión, se corrige la misma fila en vez de sumar otra) y/o el
    comentario, nombre y teléfono."""
    d = request.get_json(silent=True) or {}
    sets, params = [], {'t': token}
    if 'estrellas' in d:
        try:
            estrellas = int(d['estrellas'])
        except (TypeError, ValueError):
            return jsonify({'error': 'Calificación inválida'}), 400
        if not 1 <= estrellas <= 5:
            return jsonify({'error': 'Calificación inválida'}), 400
        sets.append('estrellas=:e'); params['e'] = estrellas
    for campo, n in (('comentario', 1000), ('nombre', 80), ('telefono', 30)):
        if campo in d:
            sets.append(f'{campo}=:{campo}'); params[campo] = _limpio(d[campo], n)
    if not sets:
        return jsonify({'error': 'Nada para actualizar'}), 400
    with engine.begin() as conn:
        res = conn.execute(text(
            'UPDATE opiniones SET ' + ', '.join(sets) + ' WHERE token=:t'), params)
    if not res.rowcount:
        return jsonify({'error': 'No encontrada'}), 404
    return jsonify({'ok': True})


@app.route('/api/opinion/<token>/google', methods=['POST'])
def api_opinion_google(token):
    """El cliente tocó "Dejar reseña en Google" (llega por sendBeacon al salir)."""
    with engine.begin() as conn:
        conn.execute(text(
            "UPDATE opiniones SET fue_google=:f WHERE token=:t AND COALESCE(fue_google,'')=''"),
            {'f': datetime.now(ARG).strftime('%Y-%m-%d %H:%M'), 't': token})
    return ('', 204)


@app.route('/api/opiniones/<int:oid>', methods=['DELETE'])
def api_opinion_borrar(oid):
    """Borra una calificación desde el panel (para limpiar pruebas)."""
    if (request.headers.get('X-Bot-Key') or request.args.get('clave')) != BOT_KEY:
        return jsonify({'error': 'No autorizado'}), 401
    with engine.begin() as conn:
        conn.execute(text('DELETE FROM opiniones WHERE id=:id'), {'id': oid})
    return jsonify({'ok': True})


@app.route('/opiniones')
def opiniones():
    if request.args.get('clave') != BOT_KEY:
        return 'No autorizado. Agregá ?clave=... a la URL.', 401
    with engine.connect() as conn:
        filas = conn.execute(text(
            'SELECT id, estrellas, comentario, nombre, telefono, origen, venta, fecha, fue_google '
            'FROM opiniones ORDER BY id DESC LIMIT 500')).mappings().all()
    filas = [dict(f, wa=_wa_numero(f['telefono'])) for f in filas]
    total = len(filas)
    promedio = round(sum(f['estrellas'] for f in filas) / total, 1) if total else 0
    por_estrella = {n: sum(1 for f in filas if f['estrellas'] == n) for n in range(5, 0, -1)}
    cupon = cupon_del_mes()
    if cupon:
        cupon['usos'] = cupon_usos(cupon['codigo'])
    return render_template('opiniones.html', filas=filas, total=total,
                           promedio=promedio, por_estrella=por_estrella, clave=BOT_KEY,
                           cupon=cupon)


# ── Catálogos mayoristas (QR en el showroom) ──────────────────────────────────
# El QR abre /mayoristas. La primera vez el cliente deja nombre, comercio y
# WhatsApp (queda como contacto en /mayoristas/admin); se le guarda una cookie
# y desde ahí ve y descarga los PDF sin volver a completar nada. Los PDF se
# suben/reemplazan desde el panel y viven en la base (sobreviven a los deploys).

MAY_COOKIE = 'bhd_may'


def _hoy():
    return datetime.now(ARG).strftime('%Y-%m-%d %H:%M')


def _may_cliente():
    # Cliente mayorista de la cookie, o None
    tok = request.cookies.get(MAY_COOKIE, '')
    if not re.fullmatch(r'[0-9a-f]{32}', tok):
        return None
    with engine.connect() as conn:
        row = conn.execute(text('SELECT id, nombre FROM may_clientes WHERE token=:t'),
                           {'t': tok}).mappings().first()
    return dict(row) if row else None


def _may_catalogos():
    with engine.connect() as conn:
        return [dict(r) for r in conn.execute(text(
            'SELECT id, titulo, bytes, fecha FROM may_catalogos ORDER BY id')).mappings()]


def _con_cookie(resp, token):
    resp.set_cookie(MAY_COOKIE, token, max_age=60 * 60 * 24 * 365, httponly=True,
                    samesite='Lax', secure=request.is_secure or
                    request.headers.get('X-Forwarded-Proto') == 'https')
    return resp


@app.route('/mayoristas')
def mayoristas():
    cli = _may_cliente()
    if cli:
        with engine.begin() as conn:
            conn.execute(text('UPDATE may_clientes SET ultima=:f, visitas=visitas+1 WHERE id=:id'),
                         {'f': _hoy(), 'id': cli['id']})
    return render_template('mayoristas.html', cliente=cli,
                           catalogos=_may_catalogos() if cli else [],
                           whatsapp=WHATSAPP_BHD, direccion=SHOWROOM_DIR)


@app.route('/api/mayoristas/registro', methods=['POST'])
def may_registro():
    d = request.get_json(silent=True) or {}
    nombre, comercio = _limpio(d.get('nombre'), 80), _limpio(d.get('comercio'), 100)
    telefono, localidad = _limpio(d.get('telefono'), 30), _limpio(d.get('localidad'), 80)
    if not nombre or not comercio:
        return jsonify({'error': 'Completá tu nombre y el nombre del comercio.'}), 400
    digitos = re.sub(r'\D', '', telefono)
    if len(digitos) < 8:
        return jsonify({'error': 'Revisá el número de WhatsApp.'}), 400
    with engine.begin() as conn:
        # Si ya se registró (otro celular, borró la cookie) se reusa su ficha
        existentes = conn.execute(text('SELECT id, token, telefono FROM may_clientes')).mappings().all()
        previo = next((r for r in existentes
                       if re.sub(r'\D', '', r['telefono'])[-8:] == digitos[-8:]), None)
        if previo:
            token = previo['token']
            conn.execute(text(
                'UPDATE may_clientes SET nombre=:n, comercio=:c, telefono=:t, localidad=:l, '
                'ultima=:f, visitas=visitas+1 WHERE id=:id'),
                {'n': nombre, 'c': comercio, 't': telefono, 'l': localidad,
                 'f': _hoy(), 'id': previo['id']})
        else:
            token = uuid.uuid4().hex
            conn.execute(text(
                'INSERT INTO may_clientes (nombre, comercio, telefono, localidad, token, fecha, ultima) '
                'VALUES (:n, :c, :t, :l, :tok, :f, :f)'),
                {'n': nombre, 'c': comercio, 't': telefono, 'l': localidad,
                 'tok': token, 'f': _hoy()})
    return _con_cookie(jsonify({'ok': True}), token)


@app.route('/mayoristas/catalogo/<int:cid>')
def may_catalogo(cid):
    cli = _may_cliente()
    if not cli and request.args.get('clave') != BOT_KEY:
        return redirect('/mayoristas')
    with engine.connect() as conn:
        row = conn.execute(text('SELECT archivo, datos FROM may_catalogos WHERE id=:id'),
                           {'id': cid}).mappings().first()
    if not row:
        return redirect('/mayoristas')
    if cli:
        with engine.begin() as conn:
            conn.execute(text('INSERT INTO may_descargas (cliente_id, catalogo_id, fecha) '
                              'VALUES (:c, :k, :f)'), {'c': cli['id'], 'k': cid, 'f': _hoy()})
    nombre = re.sub(r'[^\w .()-]', '', row['archivo']) or 'catalogo.pdf'
    return Response(bytes(row['datos']), mimetype='application/pdf', headers={
        'Content-Disposition': f'inline; filename="{nombre}"',
        'Cache-Control': 'private, no-store'})


def _admin_ok():
    return (request.headers.get('X-Bot-Key') or request.args.get('clave')
            or request.form.get('clave')) == BOT_KEY


@app.route('/api/mayoristas/catalogos', methods=['POST'])
def may_subir():
    # Alta de catálogo, o reemplazo del PDF si viene `reemplaza` (id)
    if not _admin_ok():
        return jsonify({'error': 'No autorizado'}), 401
    f = request.files.get('pdf')
    titulo = _limpio(request.form.get('titulo'), 100)
    if not f or not titulo:
        return jsonify({'error': 'Falta el título o el archivo.'}), 400
    datos = f.read()
    if not datos.startswith(b'%PDF'):
        return jsonify({'error': 'El archivo tiene que ser un PDF.'}), 400
    reemplaza = request.form.get('reemplaza', '')
    params = {'t': titulo, 'a': _limpio(f.filename, 150) or 'catalogo.pdf',
              'd': datos, 'b': len(datos), 'f': _hoy()}
    with engine.begin() as conn:
        if reemplaza.isdigit():
            params['id'] = int(reemplaza)
            conn.execute(text('UPDATE may_catalogos SET titulo=:t, archivo=:a, datos=:d, '
                              'bytes=:b, fecha=:f WHERE id=:id'), params)
        else:
            conn.execute(text('INSERT INTO may_catalogos (titulo, archivo, datos, bytes, fecha) '
                              'VALUES (:t, :a, :d, :b, :f)'), params)
    return jsonify({'ok': True})


@app.route('/api/mayoristas/catalogos/<int:cid>', methods=['DELETE'])
def may_borrar(cid):
    if not _admin_ok():
        return jsonify({'error': 'No autorizado'}), 401
    with engine.begin() as conn:
        conn.execute(text('DELETE FROM may_catalogos WHERE id=:id'), {'id': cid})
    return jsonify({'ok': True})


@app.route('/api/mayoristas/clientes/<int:cid>', methods=['DELETE'])
def may_borrar_cliente(cid):
    if not _admin_ok():
        return jsonify({'error': 'No autorizado'}), 401
    with engine.begin() as conn:
        conn.execute(text('DELETE FROM may_descargas WHERE cliente_id=:id'), {'id': cid})
        conn.execute(text('DELETE FROM may_clientes WHERE id=:id'), {'id': cid})
    return jsonify({'ok': True})


@app.route('/mayoristas/admin')
def may_admin():
    if not _admin_ok():
        return 'No autorizado. Agregá ?clave=... a la URL.', 401
    with engine.connect() as conn:
        clientes = [dict(r) for r in conn.execute(text(
            'SELECT c.id, c.nombre, c.comercio, c.telefono, c.localidad, c.fecha, c.ultima, '
            'c.visitas, (SELECT COUNT(*) FROM may_descargas d WHERE d.cliente_id=c.id) AS descargas '
            'FROM may_clientes c ORDER BY c.ultima DESC LIMIT 1000')).mappings()]
    for c in clientes:
        c['wa'] = _wa_numero(c['telefono'])
    return render_template('mayoristas_admin.html', clientes=clientes,
                           catalogos=_may_catalogos(), clave=BOT_KEY)


@app.route('/')
def home():
    return 'Bot de atención BHD — OK'


if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5004))
    print(f'\n  Bot BHD corriendo en: http://localhost:{port}/probar?clave={BOT_KEY}\n')
    app.run(debug=False, host='0.0.0.0', port=port)
