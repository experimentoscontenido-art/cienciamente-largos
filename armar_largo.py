"""
armar_largo.py  -  Arma un video largo horizontal (1920x1080) a partir de un guion en escenas.

Entrada (payload JSON):
  id_ejecucion  (opcional)  nombre de la tanda
  titulo        titulo del video
  capitulos     [{indice, titulo, tipo, escena_inicio}]
  escenas       [{capitulo, texto, busquedas: [terminos en ingles]}]

Salida (carpeta salida/):
  video_final.mp4, capitulos.json, creditos.json, guion.txt, id.txt, titulo.txt

Como se usa:
  - En GitHub Actions: lee el evento (repository_dispatch) solo.
  - A mano:  python armar_largo.py ejemplo_payload.json
  - Prueba sin internet (sin voz ni Pixabay, solo para probar FFmpeg):  MODO_PRUEBA=1 python armar_largo.py ejemplo_payload.json
"""
import asyncio
import json
import os
import random
import re
import subprocess
import sys
import time

import requests

# ---------------------------------------------------------------------------
# AJUSTES
# ---------------------------------------------------------------------------
FPS = 30
ANCHO, ALTO = 1920, 1080
VOZ = "es-CR-JuanNeural"
RITMO = "+8%"
MAX_INTENTOS_TTS = 6
PAUSA_ENTRE_ESCENAS = 0.4      # segundos de silencio al final de cada escena
SEGUNDOS_POR_CLIP = 7          # cada cuantos segundos cambia el clip dentro de una escena
MAX_CLIPS_POR_ESCENA = 4
VOLUMEN_NARRACION = 1.56
VOLUMEN_MUSICA = 0.21          # antes 0.234 (10% menos)

# Marca de agua (arriba a la derecha). Si el archivo no existe, el video sale sin marca.
MARCA_AGUA = "assets/marca_agua.png"
MARCA_ANCHO = 220              # ancho en pixeles (el video mide 1920 de ancho)
MARCA_MARGEN = 30              # distancia al borde superior y derecho, en pixeles
MARCA_OPACIDAD = 0.85          # 1.0 = totalmente opaca, 0.5 = mitad transparente

CARPETA_TRABAJO = "trabajo"
CARPETA_SALIDA = "salida"
CARPETA_MUSICA = "assets/musica"

MODO_PRUEBA = os.environ.get("MODO_PRUEBA") == "1"
PIXABAY_KEY = os.environ.get("PIXABAY_API_KEY", "")

# ---------------------------------------------------------------------------
# DICCIONARIO DE PRONUNCIACION (solo afecta a la voz)
# Palabra tal como aparece -> como tiene que sonar. Para agregar una, suma una linea.
# ---------------------------------------------------------------------------
PRONUNCIACIONES = {
    "like": "laik",
    "likes": "laiks",
    "Wi-Fi": "guai fai",
    "WiFi": "guai fai",
    "CienciaMente": "Ciencia Mente",
}

UNIDADES = {
    "°C": " grados Celsius",
    "°F": " grados Fahrenheit",
    "km/h": " kilómetros por hora",
    "km²": " kilómetros cuadrados",
    "cm²": " centímetros cuadrados",
    "m²": " metros cuadrados",
}

MEDIDAS = {
    "km": ("kilómetro", "kilómetros"),
    "kg": ("kilogramo", "kilogramos"),
    "cm": ("centímetro", "centímetros"),
    "mm": ("milímetro", "milímetros"),
}

ESPACIOS_MILES = " \u00a0\u202f\u2009"

# ---------------------------------------------------------------------------
# NUMEROS A LETRAS (red de seguridad: la IA ya escribe todo en letras,
# pero si se le escapa algun digito se convierte aca)
# ---------------------------------------------------------------------------
_UNIDADES = [
    "cero", "uno", "dos", "tres", "cuatro", "cinco", "seis", "siete", "ocho", "nueve",
    "diez", "once", "doce", "trece", "catorce", "quince", "dieciséis", "diecisiete",
    "dieciocho", "diecinueve", "veinte", "veintiuno", "veintidós", "veintitrés",
    "veinticuatro", "veinticinco", "veintiséis", "veintisiete", "veintiocho", "veintinueve",
]
_DECENAS = {3: "treinta", 4: "cuarenta", 5: "cincuenta", 6: "sesenta", 7: "setenta",
            8: "ochenta", 9: "noventa"}
_CENTENAS = {1: "ciento", 2: "doscientos", 3: "trescientos", 4: "cuatrocientos",
             5: "quinientos", 6: "seiscientos", 7: "setecientos", 8: "ochocientos",
             9: "novecientos"}


def _menor_mil(n, apocope):
    """Numero 0..999. Con apocope: 'un' y 'veintiún' (cuando va antes de mil o millones)."""
    if n < 30:
        if apocope and n == 1:
            return "un"
        if apocope and n == 21:
            return "veintiún"
        return _UNIDADES[n]
    if n < 100:
        d, u = divmod(n, 10)
        if u == 0:
            return _DECENAS[d]
        return f"{_DECENAS[d]} y {'un' if (u == 1 and apocope) else _UNIDADES[u]}"
    if n == 100:
        return "cien"
    c, resto = divmod(n, 100)
    if resto == 0:
        return _CENTENAS[c]
    return f"{_CENTENAS[c]} {_menor_mil(resto, apocope)}"


def numero_a_letras(n, apocope=False):
    if n < 1000:
        return _menor_mil(n, apocope)
    if n < 1_000_000:
        miles, resto = divmod(n, 1000)
        texto = "mil" if miles == 1 else f"{_menor_mil(miles, True)} mil"
        if resto:
            texto += " " + _menor_mil(resto, apocope)
        return texto
    if n < 10 ** 12:
        millones, resto = divmod(n, 1_000_000)
        texto = "un millón" if millones == 1 else f"{numero_a_letras(millones, True)} millones"
        if resto:
            texto += " " + numero_a_letras(resto, apocope)
        return texto
    return " ".join(_UNIDADES[int(d)] for d in str(n))


def digitos_a_letras(texto):
    """Convierte cualquier numero que haya quedado con digitos en su lectura con letras."""
    return re.sub(r"\d+", lambda m: numero_a_letras(int(m.group(0))), texto)


# ---------------------------------------------------------------------------
# NORMALIZACION DEL TEXTO PARA LA VOZ
# ---------------------------------------------------------------------------
def _convertir_numero(m):
    s = m.group(0)

    if re.fullmatch(r"\d{1,3}(?:\.\d{3})+,\d+", s):          # 1.234,56
        entero, dec = s.split(",")
        entero = entero.replace(".", "")
        return f"{entero} punto {' '.join(dec) if len(dec) > 2 else dec}"

    if re.fullmatch(r"\d{1,3}(?:[.,]\d{3})+", s) and not s.startswith("0"):   # 13.000 / 13,000
        return re.sub(r"[.,]", "", s)

    if re.fullmatch(r"\d+[.,]\d+", s):                        # 1.3 / 1,3 / 3,14159
        entero, dec = re.split(r"[.,]", s)
        if len(dec) > 2:
            dec = " ".join(dec)
        return f"{entero} punto {dec}"

    return s


def _medida_singular(m):
    return "1 " + MEDIDAS[m.group(1).lower()][0]


def _medida_plural(m):
    return MEDIDAS[m.group(1).lower()][1]


def normalizar_para_voz(texto):
    # Guiones especiales entre letras (micro‑ecosistemas, semi‑controlados) -> espacio; guion blando -> nada
    texto = texto.replace("\u00ad", "")
    texto = re.sub(r"(?<=\w)[\u2010\u2011\u2012\u2013\u2014\u2212](?=\w)", " ", texto)

    texto = re.sub(
        r"(?<![\d.,])\d{1,3}(?:[" + ESPACIOS_MILES + r"]\d{3})+(?!\d)",
        lambda m: re.sub("[" + ESPACIOS_MILES + "]", "", m.group(0)),
        texto,
    )
    texto = re.sub(r"\d+(?:[.,]\d+)*", _convertir_numero, texto)
    texto = re.sub(r"\s*%", " por ciento", texto)

    for simbolo, lectura in UNIDADES.items():
        texto = re.sub(re.escape(simbolo), lectura, texto, flags=re.IGNORECASE)

    texto = re.sub(r"(\d)(km|kg|cm|mm)(?![\w/²])", r"\1 \2", texto, flags=re.IGNORECASE)
    texto = re.sub(r"(?<![\w.,])1\s*(km|kg|cm|mm)(?![\w/²])", _medida_singular, texto, flags=re.IGNORECASE)
    texto = re.sub(r"(?<![^\W\d_])(km|kg|cm|mm)(?![\w/²])", _medida_plural, texto, flags=re.IGNORECASE)

    for palabra, lectura in PRONUNCIACIONES.items():
        patron = r"(?<!\w)" + re.escape(palabra) + r"(?!\w)"
        texto = re.sub(patron, lectura, texto, flags=re.IGNORECASE)

    texto = re.sub(r"[ \t]{2,}", " ", texto).strip()
    return digitos_a_letras(texto)


# ---------------------------------------------------------------------------
# UTILIDADES
# ---------------------------------------------------------------------------
def ejecutar(cmd):
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        print("COMANDO FALLO:", " ".join(str(c) for c in cmd))
        print(r.stderr[-3000:])
        raise RuntimeError("Fallo un comando de FFmpeg")


def duracion(ruta):
    r = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "json", ruta],
        capture_output=True, text=True, check=True,
    )
    return float(json.loads(r.stdout)["format"]["duration"])


def formato_tiempo(segundos):
    m, s = divmod(int(segundos), 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def cargar_payload():
    # 1) Si se pasa un archivo JSON como argumento, se usa ese (uso a mano)
    if len(sys.argv) > 1 and os.path.exists(sys.argv[1]):
        with open(sys.argv[1], encoding="utf-8") as f:
            return json.load(f)
    # 2) Si no, se lee el evento de GitHub (repository_dispatch)
    ruta_evento = os.environ.get("GITHUB_EVENT_PATH")
    if ruta_evento and os.path.exists(ruta_evento):
        with open(ruta_evento, encoding="utf-8") as f:
            evento = json.load(f)
        if evento.get("client_payload"):
            return evento["client_payload"]
    # 3) Ejecucion manual desde GitHub sin payload: usa el ejemplo del repo
    if os.path.exists("ejemplo_payload.json"):
        with open("ejemplo_payload.json", encoding="utf-8") as f:
            return json.load(f)
    raise RuntimeError("No encontre el guion (payload).")


# ---------------------------------------------------------------------------
# VOZ (edge-tts) con reintentos
# ---------------------------------------------------------------------------
def preparar_edge_tts():
    import edge_tts
    import edge_tts.communicate as _edge_comm
    import edge_tts.constants as _edge_const

    # Microsoft responde 403 en el WebSocket viejo (oct 2026).
    # El host nuevo acepta el mismo token. Quitar esto cuando edge-tts >= 7.2.9 lo traiga de serie.
    nuevo = (
        "wss://api.msedgeservices.com/tts/cognitiveservices/websocket/v1"
        f"?Ocp-Apim-Subscription-Key={_edge_const.TRUSTED_CLIENT_TOKEN}"
    )
    _edge_const.WSS_URL = nuevo
    _edge_comm.WSS_URL = nuevo
    return edge_tts


async def tts_con_reintentos(edge_tts, texto, salida):
    ultimo_error = None
    for intento in range(1, MAX_INTENTOS_TTS + 1):
        try:
            communicate = edge_tts.Communicate(texto, VOZ, rate=RITMO)
            await communicate.save(salida)
            if os.path.exists(salida) and os.path.getsize(salida) > 0:
                return
            raise RuntimeError("El audio quedo vacio")
        except Exception as e:
            ultimo_error = e
            print(f"   TTS intento {intento}/{MAX_INTENTOS_TTS} fallo: {type(e).__name__}: {e}")
            if os.path.exists(salida):
                os.remove(salida)
            if intento < MAX_INTENTOS_TTS:
                espera = min(60, 5 * 2 ** (intento - 1)) + random.uniform(0, 5)
                print(f"   Esperando {espera:.0f}s...")
                await asyncio.sleep(espera)
    raise ultimo_error


def audio_de_prueba(texto, salida):
    palabras = max(1, len(texto.split()))
    ejecutar(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
              "-i", f"sine=frequency=220:duration={palabras * 0.4:.2f}", "-c:a", "libmp3lame", salida])


async def generar_audios(textos, carpeta):
    rutas = []
    edge_tts = None if MODO_PRUEBA else preparar_edge_tts()
    for i, texto in enumerate(textos):
        mp3 = f"{carpeta}/audio_{i:03d}.mp3"
        if MODO_PRUEBA:
            audio_de_prueba(texto, mp3)
        else:
            await tts_con_reintentos(edge_tts, texto, mp3)
            await asyncio.sleep(1.5)   # respiro para que Microsoft no frene con 429
        rutas.append(mp3)
        if (i + 1) % 10 == 0 or i + 1 == len(textos):
            print(f"   Audios listos: {i + 1}/{len(textos)}")
    return rutas


# ---------------------------------------------------------------------------
# CLIPS DE PIXABAY
# ---------------------------------------------------------------------------
CACHE_BUSQUEDAS = {}
USADOS = set()
DESCARGADOS = []   # [(ruta, duracion)]
CREDITOS = []


def buscar_videos(termino):
    termino = termino.strip()[:100]
    if termino in CACHE_BUSQUEDAS:
        return CACHE_BUSQUEDAS[termino]
    hits = []
    for _ in range(4):
        time.sleep(0.8)   # Pixabay permite 100 pedidos por minuto
        try:
            r = requests.get(
                "https://pixabay.com/api/videos/",
                params={"key": PIXABAY_KEY, "q": termino, "per_page": 20,
                        "safesearch": "true", "video_type": "film"},
                timeout=30,
            )
            if r.status_code == 429:
                print("   Pixabay pide esperar (429), pauso 20s...")
                time.sleep(20)
                continue
            if r.status_code != 200:
                print(f"   Pixabay respondio {r.status_code} para '{termino}'")
                break
            hits = r.json().get("hits", [])
            break
        except requests.RequestException as e:
            print(f"   Error de red buscando '{termino}': {e}")
            time.sleep(5)
    CACHE_BUSQUEDAS[termino] = hits
    return hits


def elegir_variante(hit):
    """Elige la version horizontal mas cercana a 1920 de ancho, sin archivos gigantes."""
    candidatos = []
    for nombre in ("large", "medium", "small", "tiny"):
        v = (hit.get("videos") or {}).get(nombre)
        if not v or not v.get("url") or not v.get("width") or not v.get("height"):
            continue
        if v["width"] < 1280 or v["width"] / v["height"] < 1.5:
            continue
        if v.get("size") and v["size"] > 90 * 1024 * 1024:
            continue
        candidatos.append(v)
    if not candidatos:
        return None
    candidatos.sort(key=lambda v: abs(v["width"] - 1920))
    return candidatos[0]


def descargar(url, destino):
    if os.path.exists(destino) and os.path.getsize(destino) > 0:
        return True
    for _ in range(3):
        try:
            with requests.get(url, stream=True, timeout=60) as r:
                r.raise_for_status()
                with open(destino, "wb") as f:
                    for bloque in r.iter_content(1024 * 256):
                        f.write(bloque)
            return True
        except requests.RequestException as e:
            print(f"   Error descargando clip: {e}")
            time.sleep(3)
    if os.path.exists(destino):
        os.remove(destino)
    return False


def clip_de_prueba(numero):
    ruta = f"{CARPETA_TRABAJO}/clips/prueba_{numero % 5}.mp4"
    if not os.path.exists(ruta):
        ejecutar(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
                  "-i", "testsrc2=size=1280x720:rate=25:duration=8",
                  "-vf", "format=yuv420p", "-c:v", "libx264", "-preset", "ultrafast", ruta])
    return ruta, 8.0


def conseguir_clip(terminos, indice_segmento):
    """Devuelve (ruta, duracion) de un clip para ese tramo, o (None, 0) si no hay."""
    if MODO_PRUEBA:
        return clip_de_prueba(indice_segmento)
    n = len(terminos)
    for k in range(n):
        termino = terminos[(indice_segmento + k) % n]
        # Si la busqueda completa no da nada usable, se prueba con menos palabras:
        # 'volcano eruption ash' -> 'volcano eruption' -> 'volcano'
        palabras = termino.split()
        variantes_busqueda = [termino]
        for cantidad in (2, 1):
            if len(palabras) > cantidad:
                corta = " ".join(palabras[:cantidad])
                if corta not in variantes_busqueda:
                    variantes_busqueda.append(corta)

        for busqueda in variantes_busqueda:
            for hit in buscar_videos(busqueda)[:10]:
                if hit["id"] in USADOS:
                    continue
                variante = elegir_variante(hit)
                if not variante:
                    continue
                destino = f"{CARPETA_TRABAJO}/clips/{hit['id']}.mp4"
                if descargar(variante["url"], destino):
                    USADOS.add(hit["id"])
                    duracion_clip = float(hit.get("duration") or 0)
                    DESCARGADOS.append((destino, duracion_clip))
                    CREDITOS.append({"id": hit["id"], "autor": hit.get("user", ""),
                                     "pagina": hit.get("pageURL", ""), "busqueda": busqueda})
                    if busqueda != termino:
                        print(f"   '{termino}' sin resultados usables, use '{busqueda}'")
                    return destino, duracion_clip
        print(f"   Sin clip usable para '{termino}'")

    # Sin resultado: se reutiliza algun clip ya descargado
    print(f"   Ninguna busqueda dio clip para {terminos}, reutilizo uno anterior")
    if DESCARGADOS:
        return random.choice(DESCARGADOS)
    return None, 0


def renderizar_segmento(clip, duracion_clip, frames, salida):
    segundos = frames / FPS
    if clip:
        inicio = 0.0
        if duracion_clip and duracion_clip > segundos + 1.0:
            inicio = round(random.uniform(0, duracion_clip - segundos - 0.5), 2)
        entrada = ["-stream_loop", "-1", "-ss", str(inicio), "-i", clip]
    else:
        entrada = ["-f", "lavfi", "-i", f"color=c=0x10243a:s={ANCHO}x{ALTO}:r={FPS}"]

    base = (f"scale={ANCHO}:{ALTO}:force_original_aspect_ratio=increase,"
            f"crop={ANCHO}:{ALTO},fps={FPS},format=yuv420p")

    if os.path.exists(MARCA_AGUA):
        # La marca de agua se pone en el mismo render, asi no hay que volver a codificar el video
        entrada += ["-i", MARCA_AGUA]
        filtro = (f"[0:v]{base}[v];"
                  f"[1:v]scale={MARCA_ANCHO}:-1,format=rgba,colorchannelmixer=aa={MARCA_OPACIDAD}[wm];"
                  f"[v][wm]overlay=x=W-w-{MARCA_MARGEN}:y={MARCA_MARGEN}:format=auto,format=yuv420p[out]")
        filtros = ["-filter_complex", filtro, "-map", "[out]"]
    else:
        filtros = ["-vf", base]

    ejecutar(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error"] + entrada + [
        "-frames:v", str(frames)] + filtros + [
        "-an", "-c:v", "libx264", "-preset", "veryfast", "-crf", "21",
        "-profile:v", "high", "-level", "4.2",
        "-g", str(FPS * 2), "-keyint_min", str(FPS * 2), "-sc_threshold", "0",
        salida,
    ])


# ---------------------------------------------------------------------------
# PROGRAMA PRINCIPAL
# ---------------------------------------------------------------------------
def main():
    payload = cargar_payload()
    escenas = payload["escenas"]
    capitulos = payload.get("capitulos", [])
    titulo = payload.get("titulo", "Video")
    id_ejecucion = payload.get("id_ejecucion") or time.strftime("prueba_%Y%m%d_%H%M%S")

    if not MODO_PRUEBA and not PIXABAY_KEY:
        raise RuntimeError("Falta PIXABAY_API_KEY (secreto del repositorio).")

    for carpeta in (CARPETA_TRABAJO, f"{CARPETA_TRABAJO}/clips", f"{CARPETA_TRABAJO}/audio",
                    f"{CARPETA_TRABAJO}/segmentos", CARPETA_SALIDA):
        os.makedirs(carpeta, exist_ok=True)

    print(f"Video: {titulo}  |  id: {id_ejecucion}  |  escenas: {len(escenas)}")

    # 1) Texto para la voz
    textos_voz = [normalizar_para_voz(e["texto"]) for e in escenas]
    con_digitos = [i for i, e in enumerate(escenas) if re.search(r"\d", e["texto"])]
    if con_digitos:
        print(f"Escenas que traian digitos y se convirtieron a letras: {con_digitos}")

    # 2) Audios por escena
    print("1/5  Generando audios...")
    mp3s = asyncio.run(generar_audios(textos_voz, f"{CARPETA_TRABAJO}/audio"))

    # 3) Audio de cada escena con una pausa al final, y su duracion exacta
    wavs, duraciones = [], []
    for i, mp3 in enumerate(mp3s):
        wav = f"{CARPETA_TRABAJO}/audio/escena_{i:03d}.wav"
        ejecutar(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", mp3,
                  "-af", f"apad=pad_dur={PAUSA_ENTRE_ESCENAS}", "-ar", "48000", "-ac", "2", wav])
        wavs.append(wav)
        duraciones.append(duracion(wav))

    total = sum(duraciones)
    print(f"     Duracion total de la narracion: {formato_tiempo(total)} ({total:.1f}s)")

    # 4) Planificar segmentos de video (en cuadros, para que no haya desfase)
    print("2/5  Buscando y descargando clips de video...")
    inicios_escena = []
    segmentos = []   # (frames, terminos, indice_global)
    acum = 0.0
    indice_global = 0
    for i, esc in enumerate(escenas):
        inicios_escena.append(acum)
        f_ini = round(acum * FPS)
        acum += duraciones[i]
        f_fin = round(acum * FPS)
        cuadros = max(1, f_fin - f_ini)
        n_seg = max(1, min(MAX_CLIPS_POR_ESCENA, round(duraciones[i] / SEGUNDOS_POR_CLIP)))
        base, resto = divmod(cuadros, n_seg)
        terminos = [t for t in esc.get("busquedas", []) if t.strip()] or ["nature landscape"]
        for s in range(n_seg):
            segmentos.append((base + (1 if s < resto else 0), terminos, indice_global))
            indice_global += 1

    # 5) Renderizar cada segmento con su clip
    print(f"3/5  Renderizando {len(segmentos)} segmentos de video...")
    lista = []
    for n, (frames, terminos, idx) in enumerate(segmentos):
        clip, dur_clip = conseguir_clip(terminos, idx)
        if clip is None:
            print(f"   Sin clip para el segmento {n}, uso fondo de color")
        salida = f"{CARPETA_TRABAJO}/segmentos/seg_{n:04d}.mp4"
        renderizar_segmento(clip, dur_clip, frames, salida)
        lista.append(salida)
        if (n + 1) % 10 == 0 or n + 1 == len(segmentos):
            print(f"   Segmentos listos: {n + 1}/{len(segmentos)}")

    with open(f"{CARPETA_TRABAJO}/lista_video.txt", "w") as f:
        for ruta in lista:
            f.write(f"file '{os.path.abspath(ruta)}'\n")
    ejecutar(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-f", "concat", "-safe", "0",
              "-i", f"{CARPETA_TRABAJO}/lista_video.txt", "-c", "copy",
              f"{CARPETA_TRABAJO}/video_mudo.mp4"])

    # 6) Audio final: narracion + musica de fondo
    print("4/5  Mezclando audio...")
    with open(f"{CARPETA_TRABAJO}/lista_audio.txt", "w") as f:
        for ruta in wavs:
            f.write(f"file '{os.path.abspath(ruta)}'\n")
    narracion = f"{CARPETA_TRABAJO}/narracion.wav"
    ejecutar(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-f", "concat", "-safe", "0",
              "-i", f"{CARPETA_TRABAJO}/lista_audio.txt", "-c", "copy", narracion])

    pistas = []
    if os.path.isdir(CARPETA_MUSICA):
        pistas = [p for p in os.listdir(CARPETA_MUSICA)
                  if p.lower().endswith((".mp3", ".wav", ".m4a", ".ogg"))]
    audio_final = f"{CARPETA_TRABAJO}/audio_final.wav"
    if pistas:
        musica = os.path.join(CARPETA_MUSICA, random.choice(pistas))
        print(f"     Musica elegida: {musica}")
        fin_fade = max(0.0, total - 4)
        ejecutar(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                  "-i", narracion, "-stream_loop", "-1", "-i", musica,
                  "-filter_complex",
                  f"[0:a]volume={VOLUMEN_NARRACION}[n];"
                  f"[1:a]volume={VOLUMEN_MUSICA},afade=t=in:st=0:d=3,afade=t=out:st={fin_fade:.2f}:d=4[m];"
                  "[n][m]amix=inputs=2:duration=first:dropout_transition=2:normalize=0[a];"
                  "[a]alimiter=limit=0.95[out]",
                  "-map", "[out]", audio_final])
    else:
        print("     No hay musica en assets/musica, el video va solo con narracion")
        ejecutar(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", narracion,
                  "-af", f"volume={VOLUMEN_NARRACION},alimiter=limit=0.95", audio_final])

    # 7) Video final
    print("5/5  Armando el video final...")
    ejecutar(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
              "-i", f"{CARPETA_TRABAJO}/video_mudo.mp4", "-i", audio_final,
              "-map", "0:v", "-map", "1:a",
              "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2",
              "-movflags", "+faststart", "-shortest",
              f"{CARPETA_SALIDA}/video_final.mp4"])

    # 8) Capitulos (para la descripcion de YouTube), creditos, guion
    lista_capitulos = []
    for cap in capitulos:
        idx = min(cap.get("escena_inicio", 0), len(escenas) - 1)
        inicio = 0.0 if not lista_capitulos else inicios_escena[idx]
        lista_capitulos.append({"titulo": cap["titulo"], "inicio_segundos": round(inicio, 2),
                                "timestamp": formato_tiempo(inicio)})
    final_dur = duracion(f"{CARPETA_SALIDA}/video_final.mp4")

    with open(f"{CARPETA_SALIDA}/capitulos.json", "w", encoding="utf-8") as f:
        json.dump({"duracion_segundos": round(final_dur, 2), "capitulos": lista_capitulos},
                  f, ensure_ascii=False, indent=2)
    with open(f"{CARPETA_SALIDA}/creditos.json", "w", encoding="utf-8") as f:
        json.dump(CREDITOS, f, ensure_ascii=False, indent=2)
    with open(f"{CARPETA_SALIDA}/guion.txt", "w", encoding="utf-8") as f:
        f.write("\n\n".join(e["texto"] for e in escenas))
    with open(f"{CARPETA_SALIDA}/id.txt", "w", encoding="utf-8") as f:
        f.write(id_ejecucion)
    with open(f"{CARPETA_SALIDA}/titulo.txt", "w", encoding="utf-8") as f:
        f.write(titulo)

    peso = os.path.getsize(f"{CARPETA_SALIDA}/video_final.mp4") / (1024 * 1024)
    print(f"Listo. Video final: {formato_tiempo(final_dur)} y {peso:.0f} MB.")


if __name__ == "__main__":
    main()
