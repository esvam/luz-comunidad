import os
import time
import secrets
import hashlib
from contextlib import closing
import json
import pandas as pd
import streamlit as st
import copy
import math
import re
import tempfile
import uuid
import sqlite3
from PIL import Image, ImageOps

st.set_page_config(page_title="Sistema de Luz - Comunidad", layout="wide")
DB_FILE = "luz_config_actual.json"
FOTOS_DIR = "fotos_medidores"


def verificar_clave(clave):
    import hashlib
    import hmac
    calculado = hashlib.pbkdf2_hmac("sha256", clave.encode(), bytes.fromhex("4c2d40029b1e8a89fc2571c4fcd90897"), 600000)
    return hmac.compare_digest(calculado, bytes.fromhex("f95ee2fbaf5c107b46baa51ea4ddb007b90ae061424f97a1a09789b930121185"))


COOKIE = "__Host-luz_admin"
DURACION = 30 * 86400


def sesion(token, accion="validar"):
    if not isinstance(token, str) or not re.fullmatch(r"[0-9a-f]{64}", token):
        return False
    huella = hashlib.sha256(token.encode()).hexdigest()
    ahora = int(time.time())
    with closing(sqlite3.connect(DB_FILE + ".sessions.sqlite3")) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS sesiones (id TEXT PRIMARY KEY, vence INTEGER)")
        if accion == "crear":
            db.execute("DELETE FROM sesiones WHERE vence <= ?", (ahora,))
            db.execute("INSERT INTO sesiones VALUES (?, ?)", (huella, ahora + DURACION))
        elif accion == "revocar":
            db.execute("DELETE FROM sesiones WHERE id = ?", (huella,))
        else:
            return bool(db.execute("SELECT 1 FROM sesiones WHERE id=? AND vence>?",
                                   (huella, ahora)).fetchone())
    return True


def vigente(estado):
    token = estado.get("token_admin")
    return estado.get("admin_autenticado", False) and (token is None or sesion(token))


def gestionar_acceso(estado):
    if not hasattr(st.components, "v2"):
        return False
    if estado.admin_autenticado and not vigente(estado):
        estado.admin_autenticado = False
        estado.pop("token_admin", None)
        estado.cookie_pendiente = ""
    if "cookie_pendiente" in estado or "cookie_consultada" not in estado:
        estado.cookie_consultada = True
        estado.orden_cookie = dict(id=uuid.uuid4().hex, token=estado.pop("cookie_pendiente", None))
    orden = estado.get("orden_cookie")
    if orden is None:
        return True
    puente = st.components.v2.component("luz_sesion", js="""
    export default function({data, setTriggerValue}) {
        const {id, token, name, age} = data;
        try {
            if (token !== null) {
                document.cookie = name + "=" + token +
                    "; Path=/; Secure; SameSite=Strict; Max-Age=" + (token ? age : 0);
            }
            const entry = document.cookie.split(";").map(s => s.trim())
                .find(s => s.startsWith(name + "="));
            const value = entry ? entry.slice(name.length + 1) : "";
            setTriggerValue("respuesta", {id, value});
        } catch (e) { setTriggerValue("respuesta", {id, error:true}); }
    }
    """)
    resultado = puente(key="sesion_" + orden["id"], data=dict(orden, name=COOKIE, age=DURACION),
                       on_respuesta_change=lambda: None)
    respuesta = resultado.respuesta
    if not isinstance(respuesta, dict) or respuesta.get("id") != orden["id"]:
        st.caption("Comprobando sesión…" if orden["token"] is None else "Actualizando sesión…")
        if st.button("Continuar sin recordar este dispositivo"):
            estado.pop("orden_cookie", None)
            st.rerun()
        st.stop()
    estado.pop("orden_cookie", None)
    valor = respuesta.get("value", "")
    if respuesta.get("error") or (orden["token"] is not None and valor != orden["token"]):
        st.warning("No se pudo actualizar la cookie. Revisa los permisos del navegador.")
    elif orden["token"] is None and valor and sesion(valor):
        estado.token_admin = valor
        estado.admin_autenticado = True
    return True


from datetime import datetime, timezone, timedelta
from pathlib import Path
import urllib.request
import io

KEY_PATH = Path('.luz_private_key')


def nube(llave, base=None, datos=None):
    args = dict(llave=llave, base=base, contenido=None if datos is None else json.dumps(datos, ensure_ascii=False, allow_nan=False))
    req = urllib.request.Request('https://rnhqkzptspazutcolebs.supabase.co/rest/v1/rpc/luz_estado',
        data=json.dumps(args).encode(), headers={'Content-Type':'application/json', 'apikey':'sb_publishable_FJhaEvArgMNdSkjPoNggqg_WFxKgAjO'})
    try:
        with urllib.request.urlopen(req, timeout=15) as response:
            return json.load(response)
    except (OSError, ValueError) as err:
        raise OSError('Supabase no respondió. No se reemplazaron los datos.') from err


def iniciar_base():
    if KEY_PATH.exists():
        return
    st.title('Luz · Conexión administrativa')
    st.info('Tras un reinicio del servidor, la administración debe reconectar el almacenamiento una vez.')
    with st.form('conectar', clear_on_submit=True):
        clave = st.text_input('Clave de administración', type='password')
        conectar = st.form_submit_button('Conectar y verificar')
    if conectar:
        if not verificar_clave(clave):
            st.error('Clave incorrecta.')
            st.stop()
        llave = hashlib.pbkdf2_hmac('sha256', clave.encode(), b'luz-rnhqkzptspazutcolebs-v1', 900000).hex()
        try:
            remoto = nube(llave)['datos']
            if remoto is None:
                if not os.path.isfile(DB_FILE):
                    st.error('No existe archivo local para importar. Se detuvo la inicialización.')
                    st.stop()
                local = json.loads(Path(DB_FILE).read_text(encoding='utf8'))
                local.setdefault('_revision', 0)
                if not local.get('medidores') or not nube(llave, None, local)['ok'] or json.loads(nube(llave)['datos']) != local:
                    st.error('No se pudo verificar el respaldo inicial.')
                    st.stop()
            with tempfile.NamedTemporaryFile(mode='w', dir='.', delete=False) as archivo:
                archivo.write(llave)
            os.replace(archivo.name, KEY_PATH)
            st.rerun()
        except (OSError, ValueError, KeyError):
            st.error('Sin conexión verificada. El archivo original se conserva.')
    st.stop()


def cargar_datos_disco():
    raw = nube(KEY_PATH.read_text())['datos']
    if not raw:
        raise ValueError('Sin respaldo')
    return json.loads(raw)


def fecha_lima():
    return datetime.now(timezone(timedelta(hours=-5))).strftime('%Y-%m-%d %H:%M:%S')


def persistir(data, revision, foto=None, nombre=''):
    anterior = cargar_datos_disco()
    if anterior.get('_revision', 0) != revision:
        return False
    nuevo = copy.deepcopy(data)
    nuevo['_revision'] = revision + 1
    cambios = []
    for n in dict.fromkeys([*anterior['medidores'], *nuevo['medidores']]):
        antes = anterior['medidores'].get(n, {})
        despues = nuevo['medidores'].get(n, {})
        if antes != despues:
            for k in sorted(set(antes)|set(despues)):
                if antes.get(k) != despues.get(k):
                    cambio = 'clave renovada' if k == 'acceso' else f'{k} {antes.get(k)} → {despues.get(k)}'
                    cambios.append(f'{n} · {cambio}')
    for k in ('periodo','precio_unitario','periodo_habilitado','cargos_fijos_globales','recibo'):
        if anterior.get(k) != nuevo.get(k):
            cambios.append(f'{k} {anterior.get(k)} → {nuevo.get(k)}')
    evento = {'Fecha Lima':fecha_lima(),'Usuario':('Vecino · '+nombre) if nombre else 'Administración',
              'Periodo':nuevo['periodo'],'Cambio':' / '.join(cambios) or 'Orden de filas o actualización del registro', 'Versión':revision+1}
    nuevo['registro'] = (anterior.get('registro', []) + [evento])[-500:]
    ruta = None
    try:
        if foto is not None:
            os.makedirs(FOTOS_DIR, exist_ok=True)
            base = re.sub(r'[^a-zA-Z0-9_-]', '_', nombre+'_'+data['periodo'])[:65]
            ruta = Path(FOTOS_DIR) / f'{base}_{uuid.uuid4().hex}.jpg'
            foto.save(ruta, 'JPEG')
        ok = nube(KEY_PATH.read_text(), revision, nuevo)['ok']
        if ok:
            ruta = None
        return ok
    finally:
        if ruta:
            ruta.unlink(missing_ok=True)


iniciar_base()


def guardar_datos_disco(data, foto=None, nombre=""):
    try:
        ok = persistir(data, st.session_state.revision, foto, nombre)
    except (OSError, ValueError, sqlite3.Error):
        st.error("No se pudo guardar. Revisa el archivo y los permisos del servidor.")
        st.stop()
    if not ok:
        st.error("Otra sesión guardó cambios. Recarga la página y revisa los datos antes de confirmar.")
        st.stop()
    st.session_state.revision += 1
    st.session_state.aviso = "Cambios guardados."


def hay_participantes(data):
    return any(k != "AGUA" and v["tipo"] > 0 for k, v in data["medidores"].items())


def validar_reparto(data):
    if not hay_participantes(data):
        st.error("Debe quedar al menos un participante en el reparto.")
        st.stop()


def editar_campo(original, ruta, previo, valor, ciclo):
    nuevo = copy.deepcopy(original)
    nodo = nuevo
    for k in ruta[:-1]:
        nodo = nodo[k]
    k = ruta[-1]
    if original["periodo"] != ciclo or nodo.get(k, 0) not in (previo, valor):
        raise ValueError("Otra sesión modificó el periodo o este dato. Revisa el valor guardado.")
    if valor is None or (isinstance(valor, float) and not math.isfinite(valor)):
        raise ValueError("El campo necesita un valor válido.")
    if k == "periodo" and not valor.strip():
        raise ValueError("El periodo no puede quedar vacío.")
    nodo[k] = valor
    if ruta[0] == "medidores":
        if (nodo["actual"] or nodo.get("lectura_guardada")) and nodo["actual"] < nodo["anterior"]:
            raise ValueError("La lectura actual debe ser mayor o igual a la anterior. Actualiza primero la actual.")
        if not hay_participantes(nuevo):
            raise ValueError("Debe quedar un participante en el reparto.")
    return nuevo


try:
    datos_actuales = cargar_datos_disco()
except (OSError, ValueError):
    st.error("No se pudo leer Supabase. Vuelve a intentar sin modificar los datos.")
    st.stop()

ss = st.session_state
ss.setdefault("admin_autenticado", False)
puede_recordar = gestionar_acceso(ss)
ss.setdefault("historial_undo", [])
ss.setdefault("historial_redo", [])
ss.setdefault("generacion", 0)
if "error_edicion" in ss:
    st.error(ss.pop("error_edicion"))
revision = datos_actuales.get("_revision", 0)
if ss.get("revision") != revision:
    ss.revision = revision
    ss.generacion += 1
    ss.historial_undo.clear()
    ss.historial_redo.clear()
    if "version_vista" in ss:
        st.warning("Otra sesión actualizó los datos. Revisa los valores y vuelve a confirmar.")
        ss.version_vista = revision
        st.button("Actualizar pantalla")
        st.stop()
ss.version_vista = revision
if "aviso" in ss:
    st.success(ss.pop("aviso"))


for m_name, m_vals in datos_actuales["medidores"].items():
    m_vals.setdefault("mant_com", 0.0)
    if "lectura_guardada" not in m_vals:
        m_vals["lectura_guardada"] = False
if "periodo_habilitado" not in datos_actuales:
    datos_actuales["periodo_habilitado"] = False

# --- MOTOR MATEMÁTICO ---
def calcular_resultados_comunidad(state_data):
    precio_u = state_data["precio_unitario"]
    cargos = state_data["cargos_fijos_globales"]
    medidores = state_data["medidores"]

    agua_kwh_diff = 0.0
    if "AGUA" in medidores:
        agua_vals = medidores["AGUA"]
        agua_kwh_diff = max(0.0, agua_vals["actual"] - agua_vals["anterior"])
    agua_monto_total = agua_kwh_diff * precio_u

    suma_tipos_activos = sum(int(m["tipo"]) for name, m in medidores.items() if name != "AGUA")
    if suma_tipos_activos == 0:
        suma_tipos_activos = 1

    resultados = []
    for nombre, vals in medidores.items():
        dif = max(0.0, vals["actual"] - vals["anterior"])
        consumo_soles = dif * precio_u
        tipo_val = int(vals["tipo"])

        if tipo_val == 0 or nombre == "AGUA":
            cf_val = mant_val = ap_val = er_val = afianza_val = agua_val = 0.0
        else:
            cf_val = (cargos["CF"] / suma_tipos_activos) * tipo_val
            mant_val = (cargos["MANT"] / suma_tipos_activos) * tipo_val
            ap_val = (cargos["AP"] / suma_tipos_activos) * tipo_val
            er_val = (cargos["ER"] / suma_tipos_activos) * tipo_val
            afianza_val = (cargos["Afianza"] / suma_tipos_activos) * tipo_val
            agua_val = (agua_monto_total / suma_tipos_activos) * tipo_val

        if nombre == "AGUA":
            subtotal = consumo_soles
            igv = 0.0
            total_final = subtotal + vals["mant_com"]
        else:
            subtotal = consumo_soles + cf_val + mant_val + ap_val + er_val + agua_val + afianza_val
            igv = subtotal * 0.18
            total_final = subtotal + igv + vals["mant_com"]

        resultados.append({
            "Medidor": nombre,
            "Diferencia kWh": round(dif, 2),
            "Consumo (S/)": round(consumo_soles, 2),
            "Subtotal": round(subtotal, 2),
            "TOTAL": round(total_final, 2),
            "Detalle_Completo": {
                "Lectura Anterior": vals["anterior"],
                "Lectura Actual": vals["actual"],
                "Diferencia kWh": round(dif, 2),
                "Costo Consumo": round(consumo_soles, 2),
                "Cargo Fijo (CF)": round(cf_val, 2),
                "Mantenimiento": round(mant_val, 2),
                "Alumbrado Público (AP)": round(ap_val, 2),
                "Electrificación Rural (ER)": round(er_val, 2),
                "Agua": round(agua_val, 2),
                "Afianza S.E.": round(afianza_val, 2),
                "Sub-Total": round(subtotal, 2),
                "IGV": round(igv, 2),
                "Mantenimiento Comunal": round(vals["mant_com"], 2),
                "TOTAL": round(total_final, 2)
            }
        })
    return resultados

# ==========================================
# BARRA LATERAL
# ==========================================
st.sidebar.title("📌 Menú de Navegación")
modo = st.sidebar.radio("Seleccione la sección:", ["🏠 Portal del Vecino", "🔐 Panel de Administración"])


# ==========================================
# MODO 1: PORTAL DEL VECINO (CON FOTO OPCIONAL)
# ==========================================
if modo == "🏠 Portal del Vecino":
    st.title("Registro de lectura del medidor")
    st.markdown(f"**Periodo Actual:** `{datos_actuales.get('periodo', 'MES ACTUAL')}`")

    if not datos_actuales.get("periodo_habilitado", False):
        st.warning("⏳ El periodo actual **aún no ha sido habilitado** por la administración. Por favor espere a que se habiliten los registros.")
    else:
        st.success("🟢 El periodo de registro se encuentra **Habilitado**. Ingresa la lectura manualmente. Puedes adjuntar una foto como respaldo.")

        lista_usuarios = [k for k, v in datos_actuales["medidores"].items() if v["tipo"] > 0 or k == "AGUA"]

        query_params = st.query_params
        vecino_url = query_params.get("vecino", None)

        if vecino_url and vecino_url in lista_usuarios:
            vecino_seleccionado = vecino_url
            st.info(f"👤 Medidor asignado: **{vecino_seleccionado}**")
        else:
            vecino_seleccionado = st.selectbox("👤 Seleccione su Medidor / Nombre:", lista_usuarios)

        if vecino_seleccionado:
            info_actual = datos_actuales["medidores"][vecino_seleccionado]
            lectura_anterior = float(info_actual['anterior'])

            st.markdown("---")
            st.markdown("### 📸 Foto del medidor (opcional)")
            clave = f"{revision}_{vecino_seleccionado}"
            foto_medidor = st.file_uploader("Foto opcional", type=["jpg", "jpeg", "png"], key="foto_"+clave)
            imagen = None
            if foto_medidor is not None:
                try:
                    with Image.open(foto_medidor) as original:
                        if original.width * original.height > 30000000:
                            raise ValueError
                        imagen = ImageOps.exif_transpose(original).convert("RGB")
                except (OSError, ValueError, Image.DecompressionBombError):
                    st.error("Imagen inválida o demasiado grande. Retírala o prueba otra.")
                    st.stop()
                st.image(imagen, caption="Foto de tu medidor", width=300)
            st.markdown("### 🔢 Confirmación de Lectura")
            with st.form("form_lectura_vecino"):

                nueva_lectura = st.number_input(
                    "Ingrese su Lectura Actual (kWh):",
                    value=None, key="valor_"+clave,
                    format="%.2f",
                    placeholder="Ej: 3543.50"
                )
                btn_guardar_lectura = st.form_submit_button("✅ Confirmar y Ver mi Total a Pagar")

                if btn_guardar_lectura:
                    if nueva_lectura is None or not math.isfinite(nueva_lectura):
                        st.error("❌ Por favor ingrese o confirme un número válido.")
                        st.stop()
                    elif nueva_lectura < lectura_anterior:
                        st.error(f"❌ Error de validación: Su lectura actual debe ser mayor o igual a su lectura anterior ({lectura_anterior} kWh).")
                        st.stop()
                    else:
                        info_actual.update(actual=float(nueva_lectura), lectura_guardada=True)
                        guardar_datos_disco(datos_actuales, imagen, vecino_seleccionado)
                        ss.historial_undo.clear()
                        ss.historial_redo.clear()
                        st.rerun()
            lectura_actual_guardada = float(info_actual["actual"])
            if info_actual.get("lectura_guardada", False) and lectura_actual_guardada >= lectura_anterior:
                resultados_calculados = calcular_resultados_comunidad(datos_actuales)
                datos_vecino = next((item for item in resultados_calculados if item["Medidor"] == vecino_seleccionado), None)

                if datos_vecino:
                    st.markdown("---")
                    st.markdown("### 💰 Su Resumen de Pago del Mes")
                    # Muestra limpia solo con el monto total exacto
                    if vecino_seleccionado != "AGUA" and not datos_actuales["medidores"].get("AGUA", {}).get("lectura_guardada", True):
                        st.warning("Monto provisional hasta confirmar el medidor de agua.")
                    titulo = "Consumo a repartir" if vecino_seleccionado == "AGUA" else "Total a pagar"
                    st.metric(label=f"{titulo} ({datos_actuales.get('periodo', 'MES')})", value=f"S/ {datos_vecino['TOTAL']:,.2f}")
                    st.success("🎉 ¡Todo listo! Ya quedó registrado su consumo para este periodo. Gracias por su puntualidad.")
            else:
                st.warning("⚠️ Confirma tu lectura actual para visualizar tu total a pagar.")


# ==========================================
# MODO 2: PANEL DE ADMINISTRACIÓN
# ==========================================
else:
    st.title("🔐 Panel de Administración - Acceso Restringido")

    if not st.session_state.admin_autenticado:
        st.warning("Esta sección está protegida. Por favor ingresa tu contraseña de administrador.")
        with st.form("form_login_admin"):
            password_ingresada = st.text_input("Contraseña de Administrador:", type="password")
            recordar = st.checkbox("Recordarme en este dispositivo durante 30 días", disabled=not puede_recordar)
            if not puede_recordar:
                st.caption("Para recordar la sesión, actualiza Streamlit a una versión con componentes v2.")
            btn_login = st.form_submit_button("Ingresar al Panel")

            if btn_login:
                if verificar_clave(password_ingresada):
                    if recordar:
                        token = secrets.token_hex(32)
                        sesion(token, "crear")
                        ss.token_admin = token
                        ss.cookie_pendiente = token
                    st.session_state.admin_autenticado = True
                    st.success("¡Acceso concedido!")
                    st.rerun()
                else:
                    st.error("Contraseña incorrecta. Acceso denegado.")
    else:
        if st.sidebar.button("🔒 Cerrar Sesión Admin"):
            token = ss.get("token_admin")
            if token:
                sesion(token, "revocar")
                ss.pop("token_admin", None)
            ss.cookie_pendiente = ""
            ss.historial_undo.clear()
            ss.historial_redo.clear()
            st.session_state.admin_autenticado = False
            st.rerun()

        def aplicar(nuevo):
            guardar_datos_disco(nuevo)
            ss.generacion += 1
            ss.historial_undo.append(copy.deepcopy(datos_actuales))
            ss.historial_redo.clear()
            st.rerun()

        for col, etiqueta, origen, destino in zip(
            st.columns(2), ["Deshacer", "Rehacer"],
            [ss.historial_undo, ss.historial_redo], [ss.historial_redo, ss.historial_undo]
        ):
            if col.button(etiqueta, disabled=not origen) and origen:
                guardar_datos_disco(origen[-1])
                ss.generacion += 1
                destino.append(datos_actuales)
                origen.pop()
                st.rerun()

        st.caption("Cada cambio válido se guarda y recalcula al pulsar Enter o salir de la celda. Para agregar una fila, empieza por el nombre.")
        with st.form("nuevo_mes", clear_on_submit=True):
            mes = st.text_input("Nombre del nuevo periodo").strip()
            if st.form_submit_button("Pasar actuales a anteriores y cerrar el portal"):
                if not mes or mes.casefold() == datos_actuales["periodo"].strip().casefold():
                    st.error("Indica un periodo nuevo.")
                    st.stop()
                nuevo = copy.deepcopy(datos_actuales)
                nuevo.update(periodo=mes, periodo_habilitado=False)
                for m in nuevo["medidores"].values():
                    m.update(anterior=max(m["actual"], m["anterior"]), actual=0.0, lectura_guardada=False)
                aplicar(nuevo)

        # Cada evento trae solo el campo editado y el valor que vio el usuario.
        def guardar_campo(clave, ruta, previo, ciclo):
            estado = st.session_state
            if not vigente(estado):
                return
            valor = estado[clave]
            estado.pop("aviso", None)
            try:
                for intento in range(3):
                    original = cargar_datos_disco()
                    # Dos eventos rápidos pueden traer el mismo valor inicial.
                    ultimo = estado.get("ultima_edicion")
                    if ultimo and ultimo[:2] == (clave, original.get("_revision", 0)):
                        previo = ultimo[2]
                    nuevo = editar_campo(original, ruta, previo, valor, ciclo)
                    if nuevo == original:
                        return
                    rev = original.get("_revision", 0)
                    if persistir(nuevo, rev):
                        if rev != estado.revision:
                            estado.historial_undo.clear()
                            estado.generacion += 1
                        estado.historial_undo.append(original)
                        estado.historial_redo.clear()
                        estado.revision = rev + 1
                        estado.ultima_edicion = (clave, rev + 1, valor)
                        estado.aviso = f"Guardado · {' / '.join(ruta[1:] or ruta)} = {valor}"
                        return
                raise ValueError("Hubo varios cambios simultáneos.")
            except (ValueError, KeyError, OSError, sqlite3.Error) as exc:
                estado.generacion += 1
                estado.error_edicion = f"No se guardó {' / '.join(ruta)} = {valor}. {exc}"


        def campo(col, etiqueta, ruta, valor, **opciones):
            clave = f"lectura_{ss.generacion}_{json.dumps(ruta)}"
            opciones["value"] = valor
            widget = (col.checkbox if isinstance(valor, bool) else
                      col.text_input if isinstance(valor, str) else col.number_input)
            widget(etiqueta, key=clave, on_change=guardar_campo,
                   args=(clave, ruta, valor, datos_actuales["periodo"]), **opciones)

        izq, der = st.columns(2)
        campo(izq, "Periodo", ("periodo",), datos_actuales["periodo"])
        campo(der, "Precio por kWh (S/)", ("precio_unitario",),
              float(datos_actuales["precio_unitario"]), min_value=0.0, format="%.4f")
        for col, k in zip(st.columns(5), ["CF", "MANT", "AP", "ER", "Afianza"]):
            campo(col, k, ("cargos_fijos_globales", k),
                  float(datos_actuales["cargos_fijos_globales"].get(k, 0)), format="%.4f")
        campo(st, "Habilitar el portal", ("periodo_habilitado",), datos_actuales["periodo_habilitado"])

        st.subheader("Lecturas")
        medidores = datos_actuales["medidores"]
        st.caption("Lecturas en kWh · Mantenimiento en soles")
        ordenar = st.toggle("Ordenar filas", key="ordenar_filas")
        if ordenar:
            st.caption("Arrastra una fila hasta su nueva posición o usa las flechas. El orden se guarda al soltar.")
            ordenar_tabla = st.components.v2.component("orden_luz", js="""
            export default function({parentElement:p, data, setTriggerValue}) {
              p.innerHTML = '<style>.fila{display:grid;grid-template-columns:28px minmax(95px,1fr) 1fr 1fr 34px 34px;align-items:center;gap:5px;padding:6px;border-bottom:1px solid #8996a544;font:14px system-ui;cursor:grab;user-select:none}.fila:nth-child(even){background:#8297aa10}.fila span{text-align:right}.fila b{overflow-wrap:anywhere}.fila button{color:inherit;background:transparent;border:1px solid #8996a566;border-radius:6px;cursor:pointer;height:30px}.fila button:disabled{opacity:.25}.fila:hover{background:#4498aa20}.fila.destino{box-shadow:inset 0 0 0 2px #3196a3}</style><div class="fila" style="cursor:default"><b></b><b>Medidor</b><span>Anterior</span><span>Actual</span></div>';
              let desde = -1, enviado = false;
              function mover(a,b) {
                if(enviado || a<0 || b<0 || b>=data.length || a===b) return;
                enviado=true;
                setTriggerValue('mover',{desde:a,hasta:b});
              }
              data.forEach(([nombre,anterior,actual],i)=>{
                const r=document.createElement('div'); r.className='fila'; r.draggable=true;
                r.innerHTML='<strong>⠿</strong><b></b><span></span><span></span><button>↑</button><button>↓</button>';
                r.children[1].textContent=nombre;
                r.children[2].textContent=anterior.toFixed(2);
                r.children[3].textContent=actual.toFixed(2);
                r.querySelectorAll('button').forEach((btn,k)=>{
                  const j=i+(k?1:-1); btn.disabled=j<0||j>=data.length;
                  btn.title=(k?'Bajar ':'Subir ')+nombre; btn.onclick=()=>mover(i,j);
                });
                r.ondragstart=e=>{desde=i;e.dataTransfer.setData('text/plain',String(i));e.dataTransfer.effectAllowed='move'};
                r.ondragover=e=>{e.preventDefault();r.classList.add('destino')};
                r.ondragleave=()=>r.classList.remove('destino');
                r.ondrop=e=>{e.preventDefault();r.classList.remove('destino');mover(desde,i)};
                r.ondragend=()=>{desde=-1}; p.appendChild(r);
              });
            }
            """)
            nombres = list(medidores)
            filas = [[n, m["anterior"], m["actual"]] for n, m in medidores.items()]
            mov = ordenar_tabla(data=filas, key=f"orden_{revision}", on_mover_change=lambda: None).mover
            if isinstance(mov, dict):
                a, b = mov.get("desde"), mov.get("hasta")
                if all(type(i) is int and 0 <= i < len(nombres) for i in (a, b)) and a != b:
                    nombres.insert(b, nombres.pop(a))
                    aplicar(dict(datos_actuales, medidores={n: medidores[n] for n in nombres}))
        else:
            st.markdown("""<style>
            .st-key-lecturas [data-testid=stNumberInput] button{display:none}
            .st-key-lecturas input{text-align:right;font-variant-numeric:tabular-nums;padding:6px}
            .st-key-lecturas [data-testid=stHorizontalBlock]{align-items:center;gap:8px;padding:3px 6px;border-bottom:1px solid #8899aa33}
            .st-key-lecturas [data-testid=stHorizontalBlock]:hover{background:#6199ad12}
            .st-key-lecturas [data-testid=stColumn]:nth-child(4) input{background:#36a5ae12;font-weight:600}
            .st-key-lecturas [data-testid=stCheckbox]{display:flex;justify-content:center}
            @media(min-width:641px){.st-key-lecturas [data-testid=stWidgetLabel]{display:none}}
            @media(max-width:640px){.st-key-lecturas [data-testid=stHorizontalBlock]:has(strong):not(:has(input)){display:none}.st-key-lecturas [data-testid=stHorizontalBlock]{border-bottom:2px solid #8297aa55}}
            </style>""", unsafe_allow_html=True)
            with st.container(key="lecturas", gap=None):
                anchos = [1.8, .8, 1.55, 1.55, 1.25, 1.45]
                for col, titulo in zip(st.columns(anchos), ["Medidor", "Tipo", "Anterior", "Actual", "Mant. (S/)", "Confirmada"]):
                    col.markdown(f"**{titulo}**")
                for nombre, fila in medidores.items():
                    cols = st.columns(anchos)
                    cols[0].write(nombre)
                    for col, k, etiqueta in zip(cols[1:], ("tipo", "anterior", "actual", "mant_com", "lectura_guardada"),
                                                ("Tipo", "Anterior", "Actual", "Mant. S/", "Confirmada")):
                        valor = fila[k]
                        opciones = {}
                        if k == "tipo":
                            valor = int(valor)
                            opciones = dict(min_value=0, step=1)
                        elif k != "lectura_guardada":
                            valor = float(valor)
                            opciones = dict(format="%.2f", step=0.01)
                            if k != "mant_com":
                                opciones["min_value"] = 0.0
                        campo(col, etiqueta, ("medidores", nombre, k), valor, **opciones)

        with st.expander("Agregar, renombrar o eliminar medidores"):
            with st.form(f"alta_{ss.generacion}"):
                alta = st.text_input("Nuevo medidor").strip().upper()
                tipo = st.number_input("Tipo inicial", min_value=0, value=1, step=1)
                if st.form_submit_button("Agregar medidor"):
                    if not alta or alta in medidores:
                        st.error("Escribe un nombre nuevo y único.")
                    else:
                        nuevo = copy.deepcopy(datos_actuales)
                        nuevo["medidores"][alta] = dict(tipo=tipo, anterior=0.0, actual=0.0,
                                                       mant_com=0.0, lectura_guardada=False)
                        aplicar(nuevo)
            if medidores:
                elegido = st.selectbox("Medidor existente", list(medidores))
                destino = st.text_input("Nuevo nombre", key=f"nombre_{ss.generacion}").strip().upper()
                if st.button("Renombrar"):
                    if not destino or destino in medidores:
                        st.error("Escribe un nombre nuevo y único.")
                    else:
                        nuevo = copy.deepcopy(datos_actuales)
                        nuevo["medidores"][destino] = nuevo["medidores"].pop(elegido)
                        validar_reparto(nuevo)
                        aplicar(nuevo)
                if st.checkbox(f"Confirmo eliminar {elegido}", key=f"baja_{ss.generacion}_{elegido}") and st.button("Eliminar"):
                    nuevo = copy.deepcopy(datos_actuales)
                    del nuevo["medidores"][elegido]
                    validar_reparto(nuevo)
                    aplicar(nuevo)

        if os.path.exists(FOTOS_DIR):
            archivos_fotos = sorted(f for f in os.listdir(FOTOS_DIR) if f.lower().endswith((".jpg", ".png", ".jpeg")))
            if archivos_fotos:
                with st.expander(f"📁 Ver Registro de Fotos de Medidores ({len(archivos_fotos)} imágenes guardadas)"):
                    foto_seleccionada = st.selectbox("Seleccione una foto para auditar:", archivos_fotos)
                    if foto_seleccionada:
                        ruta_mostrar = os.path.join(FOTOS_DIR, foto_seleccionada)
                        st.image(ruta_mostrar, caption=foto_seleccionada, width=400)
            else:
                st.info("Aún no hay fotos registradas en este periodo.")


        st.subheader("Resumen del periodo guardado")
        st.caption("AGUA es una referencia. Su consumo ya está distribuido entre los participantes.")
        resumen = pd.DataFrame(calcular_resultados_comunidad(datos_actuales))
        if not resumen.empty:
            st.dataframe(resumen[["Medidor", "Diferencia kWh", "Consumo (S/)", "Subtotal", "TOTAL"]], use_container_width=True)

