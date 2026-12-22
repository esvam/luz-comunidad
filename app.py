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


def nube(llave, base=None, datos=None, copias=False):
    args = dict(llave=llave, base=base, contenido=None if datos is None else json.dumps(datos, ensure_ascii=False, allow_nan=False))
    recurso = 'luz_copias' if copias else 'luz_estado'
    if copias:
        args = dict(llave=llave, numero=base)
    req = urllib.request.Request('https://rnhqkzptspazutcolebs.supabase.co/rest/v1/rpc/'+recurso,
        data=json.dumps(args).encode(), headers={'Content-Type':'application/json', 'apikey':'sb_publishable_FJhaEvArgMNdSkjPoNggqg_WFxKgAjO'})
    try:
        with urllib.request.urlopen(req, timeout=15) as response:
            return json.load(response)
    except (OSError, ValueError) as err:
        raise OSError('Supabase no respondió. No se reemplazaron los datos.') from err


@st.cache_resource(show_spinner=False)
def clave_configurada():
    try:
        valor = st.secrets.get('LUZ_ADMIN_PASSWORD')
    except FileNotFoundError:
        return None
    if isinstance(valor,str) and verificar_clave(valor):
        return hashlib.pbkdf2_hmac('sha256',valor.encode(),b'luz-rnhqkzptspazutcolebs-v1',900000).hex()
    return None


def iniciar_base():
    llave=clave_configurada()
    if llave:
        if not KEY_PATH.exists() or KEY_PATH.read_text()!=llave:
            with tempfile.NamedTemporaryFile(mode='w', dir='.', delete=False) as archivo:
                archivo.write(llave)
            os.replace(archivo.name,KEY_PATH)
        return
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
    if '_origen_restauracion' in nuevo:
        cambios.append('Restauración de versión '+str(nuevo.pop('_origen_restauracion')))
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
    if foto is not None:
        ident=subir_foto(foto)
        nuevo.setdefault('fotos',[]).append(dict(id=ident,medidor=nombre,periodo=nuevo['periodo'],fecha=fecha_lima()))
    return nube(KEY_PATH.read_text(), revision, nuevo)['ok']


import zipfile


def pendientes_cierre(d):
    return [n for n,m in d['medidores'].items()
            if (m['tipo'] or n=='AGUA') and
            (not m.get('lectura_guardada') or m['actual'] < m['anterior'])]


def archivo_recibos(d):
    salida = io.BytesIO()
    with zipfile.ZipFile(salida, 'w', compression=zipfile.ZIP_DEFLATED) as z:
        for i,n in enumerate((n for n in d['medidores'] if n != 'AGUA'), 1):
            seguro = re.sub('[^a-zA-Z0-9_-]', '_', n)[:64]
            pdf = recibo_pdf(d,n)
            if not pdf.startswith(b'%PDF'):
                raise ValueError('Recibo inválido')
            z.writestr(f'{i:02d}_{seguro}.pdf', pdf)
    with zipfile.ZipFile(salida) as z:
        if z.testzip() or len(z.namelist()) != len(d['medidores']) - int('AGUA' in d['medidores']):
            raise ValueError('Archivo incompleto')
    return salida.getvalue()


def descargar_lote(d, clave):
    cantidad = sum(n!='AGUA' for n in d['medidores'])
    if pendientes_cierre(d):
        st.caption('Los recibos llevarán la marca PROVISIONAL hasta confirmar todas las lecturas requeridas.')
    if st.button(f'Preparar {cantidad} recibos en ZIP',key='lote_'+clave):
        with st.spinner('Creando y verificando los PDF…'):
            archivo = archivo_recibos(d)
        periodo = re.sub('[^a-zA-Z0-9_-]', '_', d['periodo'])
        st.download_button('Descargar todos los recibos',archivo,file_name='Luz_'+periodo+'.zip',
                           mime='application/zip',key='zip_'+clave,on_click='ignore')
        st.caption(f'{cantidad} PDF verificados. AGUA ya está repartida. Comparte solo el PDF de cada vecino.')


def servicio_fotos(identificador='', contenido=None):
    url = 'https://rnhqkzptspazutcolebs.supabase.co/functions/v1/luz-fotos'
    if identificador:
        if not re.fullmatch('[0-9a-f]{64}',identificador):
            raise ValueError('Identificador incorrecto')
        url += '?id='+identificador
    cabeceras = {'x-luz-key':KEY_PATH.read_text(),'Content-Type':'image/jpeg'}
    try:
        req = urllib.request.Request(url, data=contenido, headers=cabeceras)
        with urllib.request.urlopen(req, timeout=25) as resp:
            datos = resp.read()
        if contenido is None and hashlib.sha256(datos).hexdigest()!=identificador:
            raise ValueError('Foto incompleta')
        return datos
    except OSError as exc:
        raise OSError('No se pudo acceder al almacenamiento privado de fotos.') from exc


def subir_foto(foto):
    imagen=foto.convert('RGB')
    imagen.thumbnail((2200,2200))
    archivo=io.BytesIO()
    imagen.save(archivo,format='JPEG',quality=87,optimize=True)
    contenido=archivo.getvalue()
    if len(contenido)>4194304:
        raise ValueError('Foto demasiado grande')
    identificador=hashlib.sha256(contenido).hexdigest()
    servicio_fotos(contenido=b'')
    servicio_fotos(identificador,contenido)
    servicio_fotos(identificador)
    return identificador


def galeria(d,aplicar):
    st.subheader('Fotos de medidores')
    try:
        servicio_fotos(contenido=b'')
        st.caption('Almacenamiento privado de Supabase conectado. Cada foto se verifica al guardarse.')
    except OSError:
        st.warning('No se pudo verificar el almacenamiento de fotos. Reintenta antes de subir imágenes.')
        return
    fotos=d.get('fotos',[])
    migradas={i.get('local') for i in fotos}
    existentes=sorted(p for p in Path(FOTOS_DIR).glob('*') if p.is_file() and p.suffix.lower() in ('.jpg','.jpeg','.png') and p.name not in migradas)
    if existentes and st.button(f'Importar {len(existentes)} fotos locales a Supabase'):
        nuevo=copy.deepcopy(d)
        try:
            for p in existentes:
                with Image.open(p) as img:
                    ident=subir_foto(ImageOps.exif_transpose(img))
                nuevo.setdefault('fotos',[]).append(dict(id=ident,local=p.name,medidor=p.stem,periodo='Archivo local',fecha=fecha_lima()))
        except (OSError,ValueError):
            st.error('Importación pendiente. Se conservan las fotos locales.')
            return
        aplicar(nuevo)
    if not fotos:
        st.info('No hay fotos guardadas en la nube.')
        return
    pos=st.selectbox('Foto para revisar',list(reversed(range(len(fotos)))),format_func=lambda i: ' · '.join(fotos[i][k] for k in ('periodo','medidor','fecha')))
    try:
        contenido=servicio_fotos(fotos[pos]['id'])
        st.image(contenido,width=400)
        st.download_button('Descargar foto',contenido,file_name='medidor_'+str(pos+1)+'.jpg',mime='image/jpeg',on_click='ignore')
    except (OSError,ValueError):
        st.error('No se pudo recuperar la imagen completa.')


def tendencias(d):
    import altair as alt
    st.subheader('Consumo y saldos por medidor')
    cierres = d.get('meses', [])
    periodos = [*cierres, d]
    tablas = [movimientos(p) for p in periodos]
    opciones = list(dict.fromkeys(n for tabla in reversed(tablas) for n in tabla))
    nombre = st.selectbox('Ver evolución', [None, *opciones], format_func=lambda n:n or 'Toda la comunidad')
    filas = []
    for i,(p,tabla) in enumerate(zip(periodos,tablas)):
        grupo = [v for n,v in tabla.items() if nombre is None or n==nombre]
        if not grupo:
            continue
        filas.append({'Periodo':p['periodo'], 'Consumo':round(sum(v['kWh'] for v in grupo),2),
                      'Saldo':round(sum(max(0,v['Saldo S/']) for v in grupo),2),
                      'Abonos':round(sum(v['Pagado S/'] for v in grupo),2),
                      'Estado':'En curso' if i==len(cierres) else 'Cerrado'})
    st.caption('Los saldos de meses cerrados muestran la deuda a la fecha de cierre. El mes en curso es provisional. No se suman saldos de meses distintos.')
    if not cierres:
        st.info('Solo existe el periodo actual. El primer cierre habilitará la comparación entre meses.')
    def barras(datos,x,y,titulo,color,alto=215):
        frame=pd.DataFrame(datos)
        grafico=alt.Chart(frame).mark_bar(color=color,cornerRadiusTopLeft=4,cornerRadiusTopRight=4,size=28).encode(
            x=alt.X(x+':N',sort=None,title=None,axis=alt.Axis(labelAngle=-25 if len(datos)>4 else 0)),
            y=alt.Y(y+':Q',title=titulo,scale=alt.Scale(zero=True)),
            tooltip=[alt.Tooltip(x+':N'),alt.Tooltip(y+':Q',format=',.2f',title=titulo)])
        st.altair_chart(grafico.properties(height=alto),use_container_width=True)
    izq,der=st.columns(2)
    with izq:
        st.markdown('**Consumo mensual**')
        barras(filas,'Periodo','Consumo','kWh','#147F82')
    with der:
        st.markdown('**Saldo por cobrar**')
        barras(filas,'Periodo','Saldo','S/','#BD7730')
    st.dataframe(pd.DataFrame(filas).rename(columns={'Consumo':'kWh','Saldo':'Saldo S/','Abonos':'Pagado S/'}),hide_index=True,use_container_width=True)
    st.subheader('Saldos por vecino')
    st.caption('El saldo vencido se estima descontando los abonos primero de la deuda anterior. Los cargos de este periodo aún no se consideran vencidos.')
    detalle=[]
    for n,r in tablas[-1].items():
        if n=='AGUA':
            continue
        vencido=round(max(0.0,min(r['Saldo S/'],r['Previo S/']-r['Pagado S/'])),2)
        detalle.append({'Medidor':n,'Vencido':vencido,'Pendiente':max(0,r['Saldo S/']),'Consumo':r['kWh']})
    detalle.sort(key=lambda x:(-x['Vencido'],-x['Pendiente']))
    if detalle:
        barras(detalle,'Medidor','Vencido','Vencido (S/)','#B54C44')
        st.dataframe(pd.DataFrame(detalle).rename(columns={'Vencido':'Vencido S/','Pendiente':'Pendiente S/','Consumo':'kWh'}),hide_index=True,use_container_width=True)


iniciar_base()


def guardar_datos_disco(data, foto=None, nombre=""):
    try:
        ok = persistir(data, st.session_state.revision, foto, nombre)
    except (OSError, ValueError, sqlite3.Error):
        st.error("No se guardó el cambio. Comprueba la conexión y, si adjuntaste una foto, vuelve a intentarlo.")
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
def movimientos(d):
    salida = {}
    for r in calcular_resultados_comunidad(d):
        n = r['Medidor']
        m = d['medidores'][n]
        pago = round(sum(p['importe'] for p in m.get('abonos', [])), 2)
        saldo = m.get('arrastre', 0.0)
        total = 0.0 if n == 'AGUA' else r['TOTAL']
        pendiente = round(total + saldo - pago, 2)
        salida[n] = {'Medidor':n, 'kWh':r['Diferencia kWh'], 'Mes S/':total, 'Previo S/':saldo,
                     'Pagado S/':pago, 'Saldo S/':pendiente,
                     'Lectura':'Confirmada' if m.get('lectura_guardada') else 'Pendiente',
                     'Cobro':'Repartido' if n=='AGUA' else ('A favor' if pendiente<0 else 'Pagado' if pendiente==0 and pago else 'Sin deuda' if pendiente==0 else 'Parcial' if pago else 'Pendiente')}
    return salida


def resumen_mes(d):
    tabla = movimientos(d)
    med = d['medidores']
    faltan = [n for n,m in med.items() if (m['tipo'] or n=='AGUA') and not m.get('lectura_guardada')]
    kwh = sum(r['kWh'] for r in tabla.values())
    saldo = sum(max(0, r['Saldo S/']) for r in tabla.values())
    luz = round(sum(r['Mes S/'] - med[n]['mant_com'] for n,r in tabla.items() if n!='AGUA'), 2)
    recibo = d.get('recibo')
    cols = st.columns(4)
    cols[0].metric('Consumo · kWh', f'{kwh:,.2f}')
    cols[1].metric('Por cobrar', f'S/ {saldo:,.2f}')
    cols[2].metric('Lecturas pendientes', len(faltan))
    cols[3].metric('Diferencia con recibo', 'Sin recibo' if recibo is None else f'S/ {round(luz-recibo,2):,.2f}')
    st.caption(f'Electricidad distribuida con IGV · S/ {luz:,.2f}   |   Recibo oficial · ' + ('pendiente' if recibo is None else f'S/ {recibo:,.2f}') + '   |   La diferencia excluye mantenimiento comunal, deudas y pagos. AGUA se reparte una vez.')
    if faltan:
        st.info('Montos provisionales. Falta confirmar ' + ', '.join(faltan))
    if recibo is not None and abs(round(luz-recibo,2)) >= 0.01:
        st.warning('El reparto y el recibo no coinciden. Revisa el importe, la tarifa y los cargos antes de cerrar.')
    if d.get('meses'):
        anterior = d['meses'][-1]['medidores']
        for n,r in tabla.items():
            m = med[n]
            previo = anterior.get(n)
            if previo and (m['actual'] or m['lectura_guardada']):
                base = previo['actual'] - previo['anterior']
                if base > 0 and abs(r['kWh']-base) >= max(10, base*0.5):
                    st.warning(f"{n} · {r['kWh']:.2f} kWh frente a {base:.2f} kWh del mes anterior. Verifica la lectura.")
    return tabla


def recibo_pdf(d,n):
    from PIL import ImageDraw, ImageFont
    hoja = Image.new('RGB',(1240,1754),'white')
    lienzo = ImageDraw.Draw(hoja)
    def texto(x,y,s,t=30,c='#19364B',bold=False):
        try:
            fuente = ImageFont.truetype('DejaVuSans-Bold.ttf' if bold else 'DejaVuSans.ttf',t)
        except OSError:
            fuente = ImageFont.load_default(size=t)
        lienzo.text((x,y),str(s),font=fuente,fill=c)
    lienzo.rectangle((0,0,1240,268),fill='#15394B')
    texto(80,54,'COMUNIDAD LORENIA     /     ELECTRICIDAD',28,'#9BE2D0',True)
    texto(80,114,n[:32],48,'white',True)
    texto(80,196,d['periodo'][:46],30,'white')
    r = movimientos(d)[n]
    detalle = next(a['Detalle_Completo'] for a in calcular_resultados_comunidad(d) if a['Medidor']==n)
    texto(80,310,'Detalle de consumo',36,bold=True)
    texto(780,320,"S/ %.4f por kWh" % d['precio_unitario'],26)
    y=390
    for i,(concepto,valor) in enumerate(detalle.items()):
        if i%2==0:
            lienzo.rectangle((72,y-7,1168,y+47),fill='#F0F6F7')
        texto(92,y,concepto,27,bold=concepto=='TOTAL')
        texto(824,y,('' if i<3 else 'S/ ') + f'{valor:,.2f}',27,bold=concepto=='TOTAL')
        y+=59
    for label,k in [('Saldo anterior','Previo S/'),('Pagos registrados','Pagado S/'),('Saldo del medidor','Saldo S/')]:
        texto(92,y,label,30,bold=True)
        texto(824,y,"S/ {:,.2f}".format(r[k]),30,'#006D65',True)
        y+=65
    provisional = any(not m.get('lectura_guardada') for k,m in d['medidores'].items() if m['tipo'] or k=='AGUA')
    texto(80,1510,'PROVISIONAL · Faltan lecturas' if provisional else 'Resumen interno de consumo',30,'#006D65',True)
    texto(80,1580,'Emitido el ' + fecha_lima() + ' · Lima',24)
    texto(80,1630,'El saldo negativo representa crédito a favor. Documento interno sin valor fiscal.',23)
    archivo=io.BytesIO()
    hoja.save(archivo,format='PDF',resolution=150)
    return archivo.getvalue()


def mostrar_tabla(d, clave):
    tabla = movimientos(d)
    st.dataframe(pd.DataFrame(list(tabla.values())), hide_index=True, use_container_width=True)
    opciones = [n for n in tabla if n!='AGUA']
    if opciones:
        elegido = st.selectbox('Medidor para el recibo', opciones, key='pdf_'+clave)
        if st.button('Preparar recibo individual', key='crear_'+clave):
            st.download_button('Descargar PDF', recibo_pdf(d,elegido), file_name='Luz_'+re.sub('[^A-Za-z0-9_-]','_',elegido+'_'+d['periodo'])+'.pdf', mime='application/pdf',key='desc_'+clave, on_click='ignore')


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

        with st.form('acceso_vecino',clear_on_submit=True):
            codigo=st.text_input('Código personal del medidor',type='password',max_chars=32)
            if st.form_submit_button('Consultar mi medidor'):
                ss.huella_vecino=hashlib.sha256(codigo.strip().upper().encode()).hexdigest()
        vecino_seleccionado=next((n for n in lista_usuarios if datos_actuales['medidores'][n].get('acceso') and datos_actuales['medidores'][n]['acceso']==ss.get('huella_vecino')),None)
        if not vecino_seleccionado:
            if ss.get('huella_vecino'):
                st.error('El código no está habilitado.')
            st.caption('Solicita tu código personal a la administración.')
            st.stop()
        st.subheader(vecino_seleccionado)
        if st.button('Salir de mi medidor'):
            ss.pop('huella_vecino',None)
            st.rerun()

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
                    if vecino_seleccionado == 'AGUA':
                        st.metric(titulo, 'S/ {:.2f}'.format(datos_vecino['TOTAL']))
                    else:
                        cuenta = movimientos(datos_actuales)[vecino_seleccionado]
                        st.metric('Saldo del medidor', 'S/ {:.2f}'.format(cuenta['Saldo S/']))
                        st.caption('Mes S/ {:.2f} · Saldo anterior S/ {:.2f} · Abonos S/ {:.2f}'.format(cuenta['Mes S/'],cuenta['Previo S/'],cuenta['Pagado S/']))
                        st.download_button('Descargar recibo PDF',recibo_pdf(datos_actuales,vecino_seleccionado),'recibo.pdf','application/pdf',on_click='ignore')
                    st.success("🎉 ¡Todo listo! Ya quedó registrado su consumo para este periodo. Gracias por su puntualidad.")
            else:
                st.warning("⚠️ Confirma tu lectura actual para visualizar tu total a pagar.")


# ==========================================
# MODO 2: PANEL DE ADMINISTRACIÓN
# ==========================================
else:
    st.title("Comunidad Lorenia · Electricidad")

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

        d = datos_actuales
        med = d['medidores']
        st.subheader(d['periodo'])
        tabla = resumen_mes(d)
        seccion = st.radio('Gestión', ['Lecturas', 'Cobros y recibos', 'Periodos', 'Gráficos', 'Fotos', 'Accesos', 'Respaldos'], horizontal=True, label_visibility='collapsed')
        if seccion == 'Cobros y recibos':
            st.subheader('Conciliación del recibo general')
            with st.form(f'oficial_{revision}'):
                oficial=st.number_input('Total del recibo de electricidad (S/)',min_value=0.0,value=d.get('recibo'),format='%.2f')
                if st.form_submit_button('Guardar importe oficial'):
                    aplicar(dict(d,recibo=oficial))
            st.subheader('Cuenta de cada medidor')
            mostrar_tabla(d,'vigente')
            descargar_lote(d,'vigente')
            st.subheader('Registrar un pago')
            cuenta=st.selectbox('Medidor del pago',[n for n in med if n!='AGUA'])
            if cuenta:
                st.caption('Saldo actual · S/ {:,.2f}'.format(tabla[cuenta]['Saldo S/']))
                with st.form(f'abono_{revision}_{cuenta}',clear_on_submit=True):
                    importe=st.number_input('Importe recibido (S/)', min_value=0.0, value=None, step=0.01,format='%.2f')
                    referencia=st.text_input('Referencia o número de operación',max_chars=90)
                    if st.form_submit_button('Registrar pago'):
                        pagos=med[cuenta].get('abonos',[])
                        if not importe or not math.isfinite(importe) or round(importe,2)<=0:
                            st.error('Indica un importe positivo.')
                        elif referencia.strip() and any(p['referencia']==referencia.strip() for p in pagos):
                            st.error('Ya existe un pago con esa referencia para este medidor.')
                        else:
                            nuevo=copy.deepcopy(d)
                            nuevo['medidores'][cuenta].setdefault('abonos',[]).append(dict(fecha=fecha_lima(),importe=round(importe,2),referencia=referencia.strip()))
                            aplicar(nuevo)
                abonos=[dict(Medidor=n,**p) for n,m in med.items() for p in m.get('abonos',[])]
                if abonos:
                    st.dataframe(pd.DataFrame(abonos),hide_index=True)
                else:
                    st.caption('Todavía no hay pagos en este periodo.')
        elif seccion == 'Gráficos':
            tendencias(d)
        elif seccion == 'Fotos':
            galeria(d,aplicar)
        elif seccion == 'Accesos':
            st.subheader('Códigos personales')
            st.caption('Entrega cada código en privado. Se muestra una sola vez. Generar otro invalida el anterior.')
            activos=[n for n,m in med.items() if m['tipo'] or n=='AGUA']
            persona=st.selectbox('Medidor autorizado',activos)
            if persona:
                protegido=bool(med[persona].get('acceso'))
                st.write('Acceso activo' if protegido else 'Sin código asignado')
                if st.button('Generar código nuevo' if protegido else 'Crear código'):
                    codigo=secrets.token_hex(8).upper()
                    nuevo=copy.deepcopy(d)
                    nuevo['medidores'][persona]['acceso']=hashlib.sha256(codigo.encode()).hexdigest()
                    guardar_datos_disco(nuevo)
                    ss.historial_undo.clear()
                    ss.historial_redo.clear()
                    ss.codigo_emitido=(persona,codigo)
                    st.rerun()
                if 'codigo_emitido' in ss:
                    quien,codigo=ss.pop('codigo_emitido')
                    st.success('Código de '+quien+' · cópialo antes de salir')
                    st.code(codigo)
                if protegido and st.button('Revocar acceso'):
                    nuevo=copy.deepcopy(d)
                    nuevo['medidores'][persona].pop('acceso',None)
                    guardar_datos_disco(nuevo)
                    ss.historial_undo.clear()
                    ss.historial_redo.clear()
                    st.rerun()
            st.write('Sin código · '+(', '.join(n for n in activos if not med[n].get('acceso')) or 'Ninguno'))
        elif seccion == 'Respaldos':
            st.subheader('Respaldo y actividad')
            if clave_configurada():
                st.caption('Reconexión automática verificada · Streamlit Secrets')
            else:
                st.warning('Reconexión manual. Revisa LUZ_ADMIN_PASSWORD en Streamlit Secrets.')
            st.success(f'Supabase · versión {revision} · {len(med)} medidores')
            st.caption('Se conserva una versión privada por guardado. El archivo incluye los cierres, movimientos y hasta 500 cambios recientes. Las imágenes se conservan en Supabase Storage y el JSON contiene sus referencias.')
            st.download_button('Descargar respaldo JSON',json.dumps(d,ensure_ascii=False,indent=2).encode(),file_name=f'luz_v{revision}.json',mime='application/json', on_click='ignore')
            st.subheader('Versiones anteriores')
            st.caption('Vista previa sin cambios. Una restauración crea una versión nueva, cierra el portal y conserva solo los accesos vigentes de medidores coincidentes.')
            try:
                opciones_copia = {r['rev']: r for r in nube(KEY_PATH.read_text(),copias=True) if r['rev'] < revision}
                if opciones_copia:
                    elegida=st.selectbox('Versión para revisar',list(opciones_copia),format_func=lambda i: f"v{i} · {opciones_copia[i]['periodo']} · {opciones_copia[i]['fecha']} Lima")
                    anterior=json.loads(nube(KEY_PATH.read_text(),base=elegida,copias=True)['datos'])
                    st.caption(f"Vista previa · {anterior['periodo']} · {len(anterior['medidores'])} medidores")
                    st.dataframe(pd.DataFrame(list(movimientos(anterior).values())),hide_index=True,use_container_width=True)
                    st.download_button('Descargar esta versión',json.dumps(anterior,ensure_ascii=False,indent=2).encode(),file_name=f'luz_v{elegida}.json',mime='application/json',on_click='ignore')
                    with st.form(f'restaurar_{revision}_{elegida}'):
                        confirmar=st.text_input(f'Para restaurar, escribe RESTAURAR {elegida}')
                        if st.form_submit_button('Restaurar como nueva versión'):
                            if confirmar.strip()!=f'RESTAURAR {elegida}':
                                st.error('No se ha restaurado ninguna versión.')
                            else:
                                anterior['periodo_habilitado']=False
                                for n,m in anterior['medidores'].items():
                                    m.pop('acceso',None)
                                    if med.get(n,{}).get('acceso'):
                                        m['acceso']=med[n]['acceso']
                                anterior['_origen_restauracion']=elegida
                                aplicar(anterior)
                else:
                    st.caption('La próxima edición generará otra versión.')
            except (OSError, ValueError, KeyError, TypeError):
                st.warning('No se pudo abrir la vista previa. El estado actual se mantiene.')
            st.subheader('Actividad reciente')
            if d.get('registro'):
                st.dataframe(pd.DataFrame(d['registro'][::-1]),hide_index=True,use_container_width=True)
            else:
                st.info('El registro comienza con el primer cambio posterior a la migración.')
        elif seccion == 'Periodos':
            st.subheader('Historial mensual')
            meses=d.get('meses',[])
            if meses:
                indice=st.selectbox('Periodo cerrado',list(reversed(range(len(meses)))),format_func=lambda i:meses[i]['periodo'])
                resumen_mes(meses[indice])
                mostrar_tabla(meses[indice],'hist_'+str(indice))
                descargar_lote(meses[indice],'hist_'+str(indice))
            else:
                st.caption('El primer cierre aparecerá aquí. No se han reconstruido meses previos.')
            st.subheader('Cerrar el periodo actual')
            st.write('Se archivarán las lecturas, los pagos y los cargos. Las deudas y los créditos pasarán al siguiente periodo y el portal quedará cerrado.')
            pendientes=pendientes_cierre(d)
            if pendientes:
                st.warning('Cierre bloqueado. Confirma las lecturas de ' + ', '.join(pendientes) + ' en Lecturas.')
            with st.form(f'nuevo_mes_{revision}'):
                mes=st.text_input('Nuevo periodo, incluido el año').strip()
                aceptar=st.checkbox('Revisé los importes y confirmé todas las lecturas requeridas.')
                if st.form_submit_button('Archivar e iniciar periodo', disabled=bool(pendientes)):
                    if pendientes_cierre(d):
                        st.error('Aún faltan lecturas.')
                        st.stop()
                    if not aceptar or not mes or mes.casefold() in [x['periodo'].strip().casefold() for x in [*meses,d]]:
                        st.error('Confirma el cierre y usa un nombre de periodo nuevo.')
                    else:
                        foto_mes={k:copy.deepcopy(v) for k,v in d.items() if k not in ('meses','registro','fotos')}
                        for m in foto_mes['medidores'].values():
                            m.pop('acceso',None)
                        nuevo=copy.deepcopy(d)
                        nuevo.setdefault('meses',[]).append(foto_mes)
                        nuevo.update(periodo=mes,periodo_habilitado=False,recibo=None)
                        for n,m in nuevo['medidores'].items():
                            m.update(anterior=max(m['actual'],m['anterior']),actual=0.0,lectura_guardada=False,abonos=[],arrastre=tabla[n]['Saldo S/'])
                        aplicar(nuevo)
        if seccion!='Lecturas':
            st.stop()
        st.caption('Cada campo se guarda al pulsar Enter o salir de la celda. Para abrir un nuevo mes, usa Periodos.')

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
                    if medidores[elegido].get('abonos') or medidores[elegido].get('arrastre') or medidores[elegido].get('actual'):
                        st.error('Este medidor tiene movimientos o una lectura activa. Revisa su cuenta antes de eliminarlo.')
                        st.stop()
                    del nuevo["medidores"][elegido]
                    validar_reparto(nuevo)
                    aplicar(nuevo)

        st.subheader("Resumen del periodo guardado")
        st.caption("AGUA es una referencia. Su consumo ya está distribuido entre los participantes.")
        st.dataframe(pd.DataFrame(list(tabla.values())),hide_index=True,use_container_width=True)
