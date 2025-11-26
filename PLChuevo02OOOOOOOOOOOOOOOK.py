import network
import socket
import time
import sys
import gc
from machine import Pin
import machine
import ujson as json
import onewire, ds18x20  # DS18B20

import utime

# -------------------------
# Config WiFi
# -------------------------
SSID = "TP-Link_B6B6"
PASSWORD = "88333502"

# -------------------------
# Opcionales
# -------------------------
USE_WDT = False
WDT_TIMEOUT_MS = 10000

# -------------------------
# Variables editables (6) + 3 flags booleanos persistentes
# -------------------------
values = [0, 0, 0, 0, 0, 0]  # V1..V6
flags = [0, 0, 0, 0]            # C1..C3 (checkboxes)
FILENAME = "vals.json"

def save_all():
    try:
        data = {"values": values, "flags": flags}
        with open(FILENAME, "w") as f:
            json.dump(data, f)
        print("Guardado en flash:", data)
    except Exception as e:
        print("Error guardando:", e)

def load_all():
    global values, flags
    try:
        with open(FILENAME, "r") as f:
            loaded = json.load(f)
        # Compatibilidad: antes era una lista simple
        if isinstance(loaded, list):
            if len(loaded) == 6:
                values = loaded
            flags = [0, 0, 0, 0]
        elif isinstance(loaded, dict):
            vv = loaded.get("values", [])
            ff = loaded.get("flags", [])
            if isinstance(vv, list) and len(vv) == 6:
                values = vv
            if isinstance(ff, list) and len(ff) == 4:
                flags = [1 if int(x) else 0 for x in ff]
        print("Cargado de flash:", {"values": values, "flags": flags})
    except OSError:
        print("No hay archivo de valores; usando defaults.")
    except Exception as e:
        print("Error leyendo archivo de valores:", e)

def get_current_values():
    return values

def set_values_from_list(lst):
    global values
    parsed = []
    for v in lst:
        v = v.strip()
        try:
            parsed.append(float(v) if "." in v else int(v))
        except:
            parsed.append(v)
    while len(parsed) < 6:
        parsed.append(0)
    parsed = parsed[:6]
    changed = (parsed != values)
    if changed:
        values = parsed
    return changed

def set_flags_from_list(lst):
    # lst: ["on"/"1"/"0"/None] -> [0/1, 0/1, 0/1]
    global flags
    newf = []
    for v in lst[:4]:
        if v is None:
            newf.append(0)
        else:
            s = str(v).lower()
            newf.append(1 if (s in ("on", "1", "true", "si", "sí")) else 0)
    while len(newf) < 4:
        newf.append(0)
    changed = (newf != flags)
    if changed:
        flags = newf
    return changed

# -------------------------
# Caudalímetros
# -------------------------
PIN_SENSOR1 = 15
PIN_SENSOR2 = 14
VENTANA_TIEMPO = 1.0
CAUDAL_K1 = 450.0
CAUDAL_K2 = 450.0
DEBOUNCE_US = 200

pulsos1 = 0
pulsos2 = 0
_last_pulse1_us = 0
_last_pulse2_us = 0
_window_start_ms = time.ticks_ms()
caudal1_lph_value = 0.0
caudal2_lph_value = 0.0
frecuencia1_hz_value = 0.0
frecuencia2_hz_value = 0.0

def contar_pulso1(pin):
    global pulsos1, _last_pulse1_us
    t = time.ticks_us()
    if time.ticks_diff(t, _last_pulse1_us) > DEBOUNCE_US:
        pulsos1 += 1
        _last_pulse1_us = t

def contar_pulso2(pin):
    global pulsos2, _last_pulse2_us
    t = time.ticks_us()
    if time.ticks_diff(t, _last_pulse2_us) > DEBOUNCE_US:
        pulsos2 += 1
        _last_pulse2_us = t

entrada1 = Pin(PIN_SENSOR1, Pin.IN, Pin.PULL_UP)
entrada1.irq(trigger=Pin.IRQ_RISING, handler=contar_pulso1)
entrada2 = Pin(PIN_SENSOR2, Pin.IN, Pin.PULL_UP)
entrada2.irq(trigger=Pin.IRQ_RISING, handler=contar_pulso2)

def actualizar_caudales_si_corresponde():
    global pulsos1, pulsos2, _window_start_ms
    global caudal1_lph_value, caudal2_lph_value
    global frecuencia1_hz_value, frecuencia2_hz_value

    now_ms = time.ticks_ms()
    elapsed_ms = time.ticks_diff(now_ms, _window_start_ms)

    if elapsed_ms >= int(VENTANA_TIEMPO * 1000):
        state = machine.disable_irq()
        count1 = pulsos1
        count2 = pulsos2
        pulsos1 = 0
        pulsos2 = 0
        machine.enable_irq(state)

        ventana_s = elapsed_ms / 1000.0 if elapsed_ms > 0 else VENTANA_TIEMPO
        frecuencia1_hz_value = count1 / ventana_s
        frecuencia2_hz_value = count2 / ventana_s
        caudal1_lph_value = (count1 / CAUDAL_K1) * (3600.0 / ventana_s)
        caudal2_lph_value = (count2 / CAUDAL_K2) * (3600.0 / ventana_s)

        _window_start_ms = now_ms

# -------------------------
# DS18B20 (Temp in Hogar) en GPIO 10
# -------------------------
DS_PIN = 10
TempInHogar = None

_ds = None
_ds_rom = None
_ds_conv_start_ms = None
_DS_CONV_MS = 750

def ds18b20_init():
    global _ds, _ds_rom
    try:
        ow = onewire.OneWire(Pin(DS_PIN))
        _ds = ds18x20.DS18X20(ow)
        roms = _ds.scan()
        if roms:
            _ds_rom = roms[0]
            print("DS18B20 detectado en GPIO", DS_PIN, "ROM:", _ds_rom)
        else:
            _ds = None
            _ds_rom = None
            print("No se detectó DS18B20 en GPIO", DS_PIN)
    except Exception as e:
        _ds = None
        _ds_rom = None
        print("Error inicializando DS18B20:", e)

def ds18b20_step(now_ms):
    global _ds_conv_start_ms, TempInHogar
    if _ds is None or _ds_rom is None:
        return
    if _ds_conv_start_ms is None:
        try:
            _ds.convert_temp()
            _ds_conv_start_ms = now_ms
        except:
            _ds_conv_start_ms = None
        return
    if time.ticks_diff(now_ms, _ds_conv_start_ms) >= _DS_CONV_MS:
        try:
            t = _ds.read_temp(_ds_rom)
            TempInHogar = t
        except:
            pass
        finally:
            _ds_conv_start_ms = None

# -------------------------
# PLC y variables internas HMI


# Variables internas/estado HMI
Estado_Maquina = 0            # 0..9
Reset_HMI = 0                 # latched por botón UI
Referenciar_Valvula = 0       # latched por botón UI
LED1 = False
LED2 = False
LED3 = False
LED4 = False
numero_de_alarma = ""         # texto a mostrar en UI

# -------------------------
# CONFIGURACIÓN GENERAL
# -------------------------
CICLO_MS = 100             # Ciclo principal 100 ms
FILTRO_MS = 300            # Filtro de 300 ms (3 ciclos)
FILTRO_CICLOS = FILTRO_MS // CICLO_MS


# -------------------------
# VARIABLES DE PROCESO SIMBÓLICAS
# (en versión final se leerán de sensores reales)
# -------------------------
Temp_ACS = 35.0
SetP_ACS = 40.0
alarma_activa = False

estado_maquina = 0
timer_estado_inicio = utime.ticks_ms()

# -------------------------
# ENTRADAS DIGITALES
# -------------------------
entradas_conf = {
    "Presion_Agua": 10,
    "Pres_HI": 11,
    "Pres_LOW": 12,
    "Mod_Trif": 13,
    "Marcha": 8,
    "Modo_FrioCalor": 9,
}

# Se excluyen caudales del filtro (manejo aparte)
entradas = {}
entradas_filtradas = {}
entradas_contador = {}

for nombre, pin in entradas_conf.items():
    entradas[nombre] = Pin(pin, Pin.IN, Pin.PULL_UP)
    entradas_filtradas[nombre] = entradas[nombre].value()
    entradas_contador[nombre] = 0

# -------------------------
# SALIDAS DIGITALES (a relé)
# -------------------------
salidas_conf = {
    "Compresor": 21,
    "Bombas": 20,
    "Valv_Inversora": 19,
    "Valv_Motorizada": 18,
    "Calentador_Compresor": 17,
    "Reserva": 16,
    "Buzzer": 6
}

salidas = {}
estado_salidas = {}

for nombre, pin in salidas_conf.items():
    salidas[nombre] = Pin(pin, Pin.OUT)
    salidas[nombre].value(0)
    estado_salidas[nombre] = 0



plc_state = {
    "mode": "IDLE",
    "alarm": False,
    "t_ref_ms": time.ticks_ms(),
    "prev_start": 1,
    "prev_stop": 1,
}

def plc_control_init():
    global Estado_Maquina, Reset_HMI, Referenciar_Valvula
    global LED1, LED2, LED3, LED4, numero_de_alarma
    global estado_maquina
    global Temp_ACS, SetP_ACS
   

    # Consumir comandos HMI (ejemplo)
    if Reset_HMI == 1:
        # Tu lógica de reset de alarma
        cambiar_estado(0)
        estado_maquina=0
        Estado_Maquina=0
        numero_de_alarma = "3"
        Reset_HMI = 0  # deslatchear luego de consumir
        
        

    if Referenciar_Valvula == 1:
        # Tu lógica de referenciar válvula
        # ...
        Referenciar_Valvula = 0  # deslatchear luego de consumir



    print("Sistema iniciado. Esperando eventos...")
    ultimo_ciclo = utime.ticks_ms()


    print(estado_maquina)
    Estado_Maquina=estado_maquina
    print(Estado_Maquina)
    print("Entradas:", entradas_filtradas)
    print("Salidas:", estado_salidas)
    ahora = utime.ticks_ms()
    
        # 1. Leer entradas con filtro
    leer_entradas()
    
    # 1. simulamos entradas fisicas
    
    if flags[0] == 0:
        entradas_filtradas["Marcha"] = 0
    elif flags[0] == 1:
        entradas_filtradas["Marcha"] = 1
         
    if flags[1] == 0:
        entradas_filtradas["Modo_FrioCalor"] = 0
    elif flags[1] == 1:
        entradas_filtradas["Modo_FrioCalor"] = 1
        
    if flags[2] == 0:
        entradas_filtradas["Presion_Agua"] = 0
    elif flags[2] == 1:
        entradas_filtradas["Presion_Agua"] = 1
         
         
         
         
        # 2. Ejecutar lógica de máquina de estados
    maquina_estados()

        # 3. Actualizar salidas físicas
    escribir_salidas()

        # (opcional) debug cada ciclo
    Temp_ACS = values[0]
    SetP_ACS = values[1]

    # Lógica de estados simple de ejemplo
 
     # LED de ejemplo (vinculalos a tu lógica real)
   #  LED1 = pump_on
   #  LED2 = valve_on
   #  LED3 = plc_state["alarm"]
   #  LED4 = caudal_ok

 # ===========================================
# Control bomba de calor geotermal (agua/agua)
# Base de Máquina de Estados
# Raspberry Pi Pico 2W - MicroPython
# ===========================================




# -------------------------
# VARIABLES DE ESTADO


def tiempo_en_estado():
    """Devuelve el tiempo transcurrido (ms) desde el ingreso al estado actual"""
    return utime.ticks_diff(utime.ticks_ms(), timer_estado_inicio)

def cambiar_estado(nuevo_estado):
    """Cambia el estado y reinicia el temporizador"""
    global estado_maquina, timer_estado_inicio
    estado_maquina = nuevo_estado
    timer_estado_inicio = utime.ticks_ms()
    print(f"--> Cambio a estado {estado_maquina}")

# -------------------------
# FUNCIONES DE I/O
# -------------------------
def leer_entradas():
    """Lee entradas con filtro de 300 ms (excepto caudales)"""
    for nombre, pin in entradas.items():
        valor_actual = pin.value()
        if valor_actual == entradas_filtradas[nombre]:
            entradas_contador[nombre] = 0
        else:
            entradas_contador[nombre] += 1
            if entradas_contador[nombre] >= FILTRO_CICLOS:
                entradas_filtradas[nombre] = valor_actual
                entradas_contador[nombre] = 0
    return entradas_filtradas

def activar_salida(nombre):
    salidas[nombre].value(1)
    estado_salidas[nombre] = 1

def desactivar_salida(nombre):
    salidas[nombre].value(0)
    estado_salidas[nombre] = 0

def escribir_salidas():
    """Actualiza físicamente las salidas"""
    for nombre, estado in estado_salidas.items():
        salidas[nombre].value(estado)






# -------------------------
# FUNCIONES DE ALARMA Y CHEQUEOS
# -------------------------
def hay_alarma():
    """Chequea si alguna entrada crítica está en 0 o alarma activa"""
    global alarma_activa
    criticas = ["Presion_Agua", "Pres_HI", "Pres_LOW", "Mod_Trif"]
    for n in criticas:
        if entradas_filtradas[n] == 0:
            return True
    return alarma_activa

def apagar_todo():
    """Apaga compresor y bombas"""
    desactivar_salida("Compresor")
    desactivar_salida("Bombas")



# -------------------------
# MÁQUINA DE ESTADOS
# -------------------------
def maquina_estados():
    global estado_maquina
    if estado_maquina == 0:
        Estado_Maquina =0
        estado_0()
    elif estado_maquina == 1:
        Estado_Maquina =1
        estado_1()
    elif estado_maquina == 2:
        Estado_Maquina =2
        estado_2()
    elif estado_maquina == 3:
        Estado_Maquina =3
        estado_3()
    elif estado_maquina == 4:
        Estado_Maquina =4
        estado_4()
    elif estado_maquina == 7:
        Estado_Maquina =7
        estado_7()

# -------------------------
# ESTADOS (vacíos por ahora)
# -------------------------

def estado_0():
    cambiar_estado(1)
    pass

def estado_1():
    
    print("estamos en EM=1")
    global LED1
    global LED2
    LED1 = False # o
    LED2 = True  # o
    
    if hay_alarma():
        cambiar_estado(4)
    elif Temp_ACS < SetP_ACS:
        cambiar_estado(7)
    elif entradas_filtradas["Marcha"] == 1:
        cambiar_estado(2)
    pass

def estado_2():
    print("estamos en EM=2")
    activar_salida("Compresor")
    activar_salida("Bombas")

    
    
    if hay_alarma():
        cambiar_estado(4)
    elif entradas_filtradas["Marcha"] == 1:
        cambiar_estado(3)
    elif entradas_filtradas["Marcha"] == 0:
        cambiar_estado(1)
    
    
    
    pass

def estado_3():
    print("estamos en EM=3")

    if hay_alarma():
        cambiar_estado(4)
    elif Temp_ACS < SetP_ACS:
        cambiar_estado(7)
    elif entradas_filtradas["Marcha"] == 0:
        cambiar_estado(1)
    pass

def estado_4():
    print("estamos en EM=4 ALARMA!")
    desactivar_salida("Compresor")
    desactivar_salida("Bombas")    
    pass

def estado_7():
    global LED1
    global LED2
    print("estamos en EM=7")
    LED1 = True   # o
    LED2 = False   # o
    if hay_alarma():
        cambiar_estado(4)
    elif Temp_ACS >= SetP_ACS:
        cambiar_estado(1)
    pass









# -------------------------
# Solo visualización
# -------------------------
status_labels = [
    "Temp in Hogar (°C)",
    "Temp out Hogar (°C)",
    "Temp in Tierra (°C)",
    "Temp out Tierra (°C)",
    "Caudal Hogar (L/h)",
    "Caudal Tierra (L/h)",
    "Temp Descarga (°C)",
    "Temp Admision (°C)",
    "Temp Comp (°C)",
    "Temp ACS (°C)",
    "Pres Evap (PSI)",
    "Temp Evap (°C)",
]

status_defaults = {label: 0.0 for label in status_labels}

def get_status_values():
    actualizar_caudales_si_corresponde()
    data = dict(status_defaults)
    data["Caudal Hogar (L/h)"] = round(caudal1_lph_value, 2)
    data["Caudal Tierra (L/h)"] = round(caudal2_lph_value, 2)
    if TempInHogar is not None:
        try:
            data["Temp in Hogar (°C)"] = round(float(TempInHogar), 2)
        except:
            data["Temp in Hogar (°C)"] = TempInHogar
    
           
    data["Temp ACS (°C)"] = values[0]
      
    out = []
    for label in status_labels:
        out.append((label, data.get(label, "")))
    return out

# -------------------------
# Utilidades HTTP
# -------------------------
def url_decode(s):
    res = []
    i = 0
    s = s.replace('+', ' ')
    L = len(s)
    while i < L:
        ch = s[i]
        if ch == '%' and i + 2 < L:
            hexv = s[i+1:i+3]
            try:
                res.append(chr(int(hexv, 16)))
                i += 3
                continue
            except:
                res.append('%')
                i += 1
                continue
        res.append(ch)
        i += 1
    return ''.join(res)

def parse_form(body_bytes):
    try:
        body = body_bytes.decode('utf-8', 'ignore')
    except:
        body = str(body_bytes)
    parts = body.split('&')
    data = {}
    for p in parts:
        if '=' in p:
            k, v = p.split('=', 1)
            data[k] = url_decode(v)
        else:
            # checkboxes sin valor explícito pueden venir como clave sola
            data[p] = "on"
    # v1..v6
    vals = [data.get(f"v{i}", "0") for i in range(1, 7)]
    # c1..c3 ('on' si están marcados)
    chks = [data.get(f"c{i}", None) for i in range(1, 5)]
    return vals, chks

# -------------------------
# WiFi robusto
# -------------------------
def connect_wifi(max_wait_ms=20000):
    wlan = network.WLAN(network.STA_IF)
    wlan.active(True)
    if not wlan.isconnected():
        print("Conectando a WiFi:", SSID)
        wlan.connect(SSID, PASSWORD)
        t0 = time.ticks_ms()
        while not wlan.isconnected() and time.ticks_diff(time.ticks_ms(), t0) < max_wait_ms:
            time.sleep(0.2)
    if wlan.isconnected():
        ip = wlan.ifconfig()[0]
        print("Conectado. IP:", ip)
        return ip
    print("Fallo WiFi. Reintentando en 5s...")
    time.sleep(5)
    return connect_wifi(max_wait_ms)

def ensure_wifi():
    try:
        wlan = network.WLAN(network.STA_IF)
        if not wlan.active():
            wlan.active(True)
        if not wlan.isconnected():
            connect_wifi()
    except Exception as e:
        print("ensure_wifi error:", e)

# -------------------------
# HTML con auto-refresco y UI extendida
# -------------------------
def html_page(current_vals, prefill_vals, status_vals, prefill_flags, estado_val, leds, numero_alarma):
    # Columna izquierda: variables editables
    inputs_html = ""
    for i in range(6):
        inputs_html += (
            '<div style="margin-bottom:8px;">'
            f'<label style="display:inline-block;width:120px;">Var {i+1}:</label>'
            f'<input type="text" name="v{i+1}" value="{prefill_vals[i]}" style="padding:4px;width:160px;" />'
            '</div>'
        )
    # Columna derecha: 3 checkboxes
    checks_html = ""
    for i in range(4):
        checked = "checked" if prefill_flags[i] else ""
        checks_html += (
            '<div style="margin-bottom:10px;">'
            f'<label style="display:inline-block;width:120px;">Chk {i+1}:</label>'
            f'<input type="checkbox" name="c{i+1}" {checked} />'
            '</div>'
        )

    current_line = " | ".join([f"V{i+1}: {current_vals[i]}" for i in range(6)])

    status_rows = ""
    for idx, (label, val) in enumerate(status_vals):
        status_rows += (
            '<div style="display:flex;justify-content:space-between;gap:12px;'
            'padding:6px 0;border-bottom:1px solid #eee;">'
            f'<div style="color:#333;">{label}</div>'
            f'<div id="status-{idx}" style="font-weight:bold;color:#111;">{val}</div>'
            '</div>'
        )

    # LEDs
    led_html = ""
    for i in range(4):
        on = leds[i]
        color = "#2ecc71" if on else "#cccccc"
        border = "#27ae60" if on else "#999999"
        led_html += (
            f'<div style="display:flex;align-items:center;gap:8px;margin-right:12px;">'
            f'<div id="led{i+1}" style="width:14px;height:14px;border-radius:50%;'
            f'background:{color};border:2px solid {border};box-shadow:0 0 6px {color if on else "transparent"};"></div>'
            f'<span>LED{i+1}</span>'
            f'</div>'
        )

    # Script JS
    script = """
<script>
(function() {
  function updateStatus() {
    fetch('/api/status').then(r => r.json()).then(data => {
      if (Array.isArray(data.status)) {
        data.status.forEach((v, i) => {
          var el = document.getElementById('status-' + i);
          if (el) el.textContent = v;
        });
      }
      var f1 = document.getElementById('freq-line-1');
      if (f1 && typeof data.freq1_hz === 'number') {
        f1.textContent = 'Frecuencia caudalímetro Hogar: ' + data.freq1_hz.toFixed(2) + ' Hz';
      }
      var f2 = document.getElementById('freq-line-2');
      if (f2 && typeof data.freq2_hz === 'number') {
        f2.textContent = 'Frecuencia caudalímetro Tierra: ' + data.freq2_hz.toFixed(2) + ' Hz';
      }
      // Estado de máquina
      var est = document.getElementById('estado-maquina');
      if (est && typeof data.estado === 'number') {
        est.textContent = data.estado.toString();
      }
      // Número de alarma
      var nalar = document.getElementById('numero-alarma');
      if (nalar && typeof data.numero_de_alarma !== 'undefined') {
        nalar.textContent = data.numero_de_alarma || '';
      }
      // LEDs
      if (Array.isArray(data.leds)) {
        data.leds.forEach((on, i) => {
          var led = document.getElementById('led' + (i+1));
          if (led) {
            var color = on ? '#2ecc71' : '#cccccc';
            var border = on ? '#27ae60' : '#999999';
            led.style.background = color;
            led.style.borderColor = border;
            led.style.boxShadow = on ? ('0 0 6px ' + color) : 'transparent';
          }
        });
      }
    }).catch(() => { /* silencioso */ });
  }

  // Botones de comandos
  function postCmd(cmd) {
    fetch('/api/cmd', {
      method: 'POST',
      headers: {'Content-Type': 'application/x-www-form-urlencoded'},
      body: 'cmd=' + encodeURIComponent(cmd)
    }).catch(()=>{});
  }
  window.resetAlarma = function(){ postCmd('reset_alarm'); };
  window.refValvula   = function(){ postCmd('ref_valve'); };

  updateStatus();
  setInterval(updateStatus, 2000);
})();
</script>
"""

    return f"""<!DOCTYPE html>
<html lang="es">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Pico 2 W - Web HMI</title>
</head>
<body style="font-family:Arial,sans-serif;max-width:720px;margin:24px auto;padding:0 12px;">
  <h2>Raspberry Pi Pico 2 W - Web Server</h2>

  <h3 style="margin-top:0.5em;">Variables editables y opciones</h3>
  <form method="POST" action="/">
    <div style="display:flex;gap:24px;align-items:flex-start;flex-wrap:wrap;">
      <div style="flex:1;min-width:260px;border:1px solid #ddd;border-radius:8px;padding:10px;">
        {inputs_html}
      </div>
      <div style="flex:1;min-width:220px;border:1px solid #ddd;border-radius:8px;padding:10px;">
        <div style="font-weight:bold;margin-bottom:8px;">Opciones</div>
        {checks_html}
      </div>
    </div>
    <div style="margin-top:10px;">
      <button type="submit" style="padding:8px 12px;">Guardar</button>
      <button type="button" onclick="location.reload()" style="padding:8px 12px;margin-left:8px;">Recargar</button>
    </div>
  </form>

  <hr />
  <div style="margin:8px 0 14px 0%;">
    <strong>Valores actuales (leídos de la Pico):</strong><br/>
    <code>{current_line}</code>
  </div>

  <div style="display:flex;gap:24px;flex-wrap:wrap;">
    <div style="flex:1;min-width:260px;">
      <h3>Solo visualización</h3>
      <div style="border:1px solid #ddd;border-radius:8px;padding:8px;">
        {status_rows}
      </div>
      <div style="margin-top:12px;">
        <small id="freq-line-1">Frecuencia caudalímetro Hogar: {frecuencia1_hz_value:.2f} Hz</small><br/>
        <small id="freq-line-2">Frecuencia caudalímetro Tierra: {frecuencia2_hz_value:.2f} Hz</small>
      </div>
    </div>

    <div style="flex:1;min-width:260px;">
      <h3>Estado y control</h3>
      <div style="border:1px solid #ddd;border-radius:8px;padding:10px;margin-bottom:10px;">
        <div style="margin-bottom:8px;">
          <span style="display:inline-block;width:150px;">Indicador de estado:</span>
          <span id="estado-maquina" style="font-weight:bold;">{estado_val}</span>
        </div>
        <div style="display:flex;align-items:center;gap:10px;margin-bottom:12px;flex-wrap:wrap;">
          {led_html}
        </div>
        <div style="display:flex;align-items:center;gap:8px;margin-bottom:6px;">
          <button type="button" onclick="resetAlarma()" style="padding:6px 10px;">Reset de alarma</button>
          <span>Número de alarma:</span>
          <span id="numero-alarma" style="font-weight:bold;">{numero_alarma}</span>
        </div>
        <div>
          <button type="button" onclick="refValvula()" style="padding:6px 10px;">Referenciar válvula</button>
        </div>
      </div>
    </div>
  </div>

  {script}
</body>
</html>"""

# -------------------------
# HTTP helper
# -------------------------
def http_send_response(cl, status_line, headers_dict, body_bytes):
    try:
        headers = status_line + "\r\n"
        if "Content-Length" not in headers_dict:
            headers_dict["Content-Length"] = str(len(body_bytes))
        for k, v in headers_dict.items():
            headers += f"{k}: {v}\r\n"
        headers += "\r\n"
        cl.send(headers.encode('utf-8'))
        if body_bytes:
            cl.sendall(body_bytes)
    except Exception as e:
        print("Error enviando respuesta:", e)

# -------------------------
# Servidor principal (no bloqueante) + lazo PLC
# -------------------------
def serve():
    
    addr = socket.getaddrinfo('0.0.0.0', 80)[0][-1]
    s = socket.socket()
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    except:
        pass
    s.bind(addr)
    s.listen(2)
    try:
        s.settimeout(0.05)
    except:
        pass
    print("Servidor escuchando en puerto 80")

    wdt = None
    if USE_WDT:
        try:
            from machine import WDT
            wdt = WDT(timeout=WDT_TIMEOUT_MS)
            print("WDT habilitado")
        except Exception as e:
            print("No se pudo iniciar WDT:", e)

    last_ms = time.ticks_ms()

    while True:
        now_ms = time.ticks_ms()
        dt_ms = time.ticks_diff(now_ms, last_ms)
        last_ms = now_ms

        # Tareas periódicas
        actualizar_caudales_si_corresponde()
        ds18b20_step(now_ms)
        
        ensure_wifi()

        # Accept no bloqueante
        try:
            cl, remote = s.accept()
        except OSError:
            cl = None

        if cl is None:
            if wdt:
                try: wdt.feed()
                except: pass
            gc.collect()
            continue

        try:
            cl.settimeout(5)
            request = b""
            while True:
                chunk = cl.recv(1024)
                if not chunk:
                    break
                request += chunk
                if b"\r\n\r\n" in request:
                    break

            if not request:
                cl.close()
                continue

            try:
                header, rest = request.split(b"\r\n\r\n", 1)
            except:
                header = request
                rest = b""

            header_text = header.decode('utf-8', 'ignore')
            header_lines = header_text.split("\r\n")
            request_line = header_lines[0] if header_lines else ""
            parts = request_line.split(" ")
            method = parts[0] if len(parts) > 0 else "GET"
            path = parts[1] if len(parts) > 1 else "/"

            content_length = 0
            for h in header_lines[1:]:
                hl = h.lower()
                if hl.startswith("content-length:"):
                    try:
                        content_length = int(h.split(":", 1)[1].strip())
                    except:
                        content_length = 0

            body = rest
            remaining = content_length - len(body)
            while remaining > 0:
                chunk = cl.recv(min(1024, remaining))
                if not chunk:
                    break
                body += chunk
                remaining -= len(chunk)

            # Rutas
            if path == "/favicon.ico":
                http_send_response(cl, "HTTP/1.1 204 No Content", {"Connection": "close"}, b"")

            elif path == "/api/status":
                actualizar_caudales_si_corresponde()
                status_vals = get_status_values()
                payload = {
                    "status": [v for (_, v) in status_vals],
                    "freq1_hz": round(frecuencia1_hz_value, 2),
                    "freq2_hz": round(frecuencia2_hz_value, 2),
                    "ts": time.ticks_ms(),
                    # Extras HMI:
                    "estado": int(Estado_Maquina),
                    "leds": [1 if LED1 else 0, 1 if LED2 else 0, 1 if LED3 else 0, 1 if LED4 else 0],
                    "numero_de_alarma": numero_de_alarma,
                    "flags": flags,
                }
                resp = json.dumps(payload).encode('utf-8')
                headers = {
                    "Content-Type": "application/json; charset=utf-8",
                    "Cache-Control": "no-store",
                    "Connection": "close",
                }
                http_send_response(cl, "HTTP/1.1 200 OK", headers, resp)

            elif path == "/api/cmd" and method == "POST":
                # Comandos HMI
                try:
                    # body es x-www-form-urlencoded: cmd=reset_alarm | ref_valve
                    try:
                        body_text = body.decode('utf-8', 'ignore')
                    except:
                        body_text = str(body)
                    cmd = ""
                    for part in body_text.split('&'):
                        if '=' in part:
                            k, v = part.split('=', 1)
                        else:
                            k, v = part, "on"
                        if k == "cmd":
                            cmd = url_decode(v)
                            break
                    global Reset_HMI, Referenciar_Valvula
                    if cmd == "reset_alarm":
                        Reset_HMI = 1
                    elif cmd == "ref_valve":
                        Referenciar_Valvula = 1
                    resp = json.dumps({"ok": True, "cmd": cmd}).encode('utf-8')
                    http_send_response(cl, "HTTP/1.1 200 OK",
                        {"Content-Type": "application/json; charset=utf-8", "Connection": "close"}, resp)
                except Exception as e:
                    resp = json.dumps({"ok": False, "error": str(e)}).encode('utf-8')
                    http_send_response(cl, "HTTP/1.1 500 Internal Server Error",
                        {"Content-Type": "application/json; charset=utf-8", "Connection": "close"}, resp)

            else:
                if method == "POST":
                    try:
                        form_vals, chk_vals = parse_form(body)
                        changed_v = set_values_from_list(form_vals)
                        changed_f = set_flags_from_list(chk_vals)
                        if changed_v or changed_f:
                            save_all()
                    except Exception as e:
                        print("Error parseando POST:", e)

                current_vals = get_current_values()
                prefill_vals = [str(v) for v in current_vals]
                prefill_flags = [1 if int(x) else 0 for x in flags]
                status_vals = get_status_values()
                leds = [LED1, LED2, LED3, LED4]
                response_html = html_page(current_vals, prefill_vals, status_vals,
                                          prefill_flags, int(Estado_Maquina), leds, numero_de_alarma).encode('utf-8')

                headers = {
                    "Content-Type": "text/html; charset=utf-8",
                    "Connection": "close",
                    "Cache-Control": "no-store",
                }
                http_send_response(cl, "HTTP/1.1 200 OK", headers, response_html)

        except Exception as e:
            print("Error en conexión:", e)
        finally:
            try:
                cl.close()
            except:
                pass
            if wdt:
                try: wdt.feed()
                except: pass
            gc.collect()
        plc_control_init()
        
# -------------------------
# Programa principal
# -------------------------
def main():
    load_all()
    connect_wifi()
    plc_control_init()
    ds18b20_init()
    print("Iniciando medición de caudales:")
    print("- Hogar: GPIO %d, ventana %.2fs, K=%.1f pulsos/L" % (PIN_SENSOR1, VENTANA_TIEMPO, CAUDAL_K1))
    print("- Tierra: GPIO %d, ventana %.2fs, K=%.1f pulsos/L" % (PIN_SENSOR2, VENTANA_TIEMPO, CAUDAL_K2))
    serve()

if __name__ == "__main__":
    main()