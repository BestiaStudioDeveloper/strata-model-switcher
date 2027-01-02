# Strata Model Switcher

Web UI ligera para cambiar de motor LLM local (strata / ink2 / m5n / mg) con un clic:
activar y detener modelos, con estado en vivo de RAM, GPUs y API del motor.

**Sin dependencias.** La UI es un único archivo Python con la librería estándar
(funciona sin internet, sin CDNs) y el backend es un script bash. Diseño oscuro,
tarjetas responsivas, botones *Activar* / *Detener* y selector de modelo para el arranque automático.

![Strata Model Switcher](screenshots/switcher.png)

*Estado en vivo (RAM, GPUs, API), 4 tarjetas detectadas automáticamente.*

## Qué hace

- Muestra una tarjeta por modelo detectado (nombre, quant, descripción, chips, estado y
  **unidad de almacenamiento**: disco/partición con modelo y tamaño leídos de `/sys`,
  cifs/nfs/autofs con su origen, y la ruta completa en el tooltip).
- **Múltiples vistas de los modelos** (selector de vista en la línea superior y
  pestaña «Vistas» con galería de previsualizaciones): tarjetas, agrupada por
  motor, tabla compacta o mini — la preferencia se guarda en el servidor
  (ver [Vistas](#vistas-elige-cómo-mostrar-los-modelos)).
- **Descubrimiento automático de modelos**: cualquier carpeta en `~/ai/models/` con
  `model.json` (o `profile.json`) aparece en la UI sin tocar código ni reiniciar.
- Botones *Activar* / *Detener* con modal de confirmación; carga y descarga en vivo.
- Barra de progreso de descarga por tarjeta (GB de GGUF en disco).
- **Línea superior**: load average, uptime, el **modelo** en ejecución (o de
  arranque) y el **API** (`:8080`), con el **selector de vista** pegado a la
  derecha.
- **Tarjeta de estado** (una sola): **CPU** (uso % y temp del sensor BMC),
  **RAM** (usada/total) y **cache** en una línea; debajo cada **GPU**
  (`nvidia-smi`: VRAM, uso, vatios y **temperatura**, con aviso ámbar >75 °C /
  rojo >85 °C); y al final la **RED** — enlace de la ruta por defecto (velocidad
  negociada) y throughput **bajada/subida** (RX/TX en MB/s) de la ventana ~5 s
  anterior. La interfaz se puede forzar con `NET_IFACE`.
- **Ventiladores BMC** (Supermicro X9): tarjeta en la barra superior con **una
  línea por ventilador conectado** (los conectores sin lectura de RPM, p.ej. FAN A
  desconectado, no se muestran) — conector de placa, RPM en vivo y objetivo (Auto (GPU) =
  curva por temperatura de GPU, Auto (CPU) = curva por temperatura de CPU, o % fijo) — con persistencia entre reinicios
  (ver [Ventiladores BMC](#ventiladores-bmc)).
- **Tiempos de carga por modelo**: duración medida de la última carga, ETA de
  la carga en curso y estimación al activar (ver [Tiempos de carga](#tiempos-de-carga)).
- **Motores alternativos por tarjeta**: `qwen4-404` (404 Engine, el Q4E con la
  escritura reescrita para la P100) y `qwen4-mag` (Magnitude 0.3.59, servicio
  persistente en `:10100` — su tarjeta usa `health_url` en `model.json` para
  consultar su propia API en vez del `/health` del strata server).
- **Pestaña «Ajustes»**: todo lo seleccionable en un sitio — vista de modelos,
  motores visibles (`ui_engines`, patrón de `ui_view`), modelo de arranque,
  ventiladores BMC (maestro/modo/slots/ventana y tope nocturno) y backups.
  La barra superior deja un resumen de ventiladores (modo + RPM) con click a Ajustes.
- **Motores con nombre canónico** (registro `ENGINE_META`): `q4e` (Qwen4-35B-A3B),
  `strata-split-2` (Qwen4-35B-A3B · Flash-Next · Edge0), `ink2` (Inkling 2 Mini),
  `m5n` (Mistral 5 Nano 95B), `mg` (Muse Glimmer 1.5 30B), `ds4` (DeepSeek V4 /
  V4.1 Flash), `hy41` (Hy4.1 flash 220B), `404 Engine` (Qwen4-35B-A3B),
  `Magnitude` (Qwen4-35B-A3B) y `fle` (FLE · Vulkan, Llama 3.2 1B — el modelo
  de prueba de FLE Link; los motores CUDA de FLE piden sm_75+ y las P100 son
  Pascal, así que el stack FLE arranca por Vulkan). En Ajustes se ven como
  «etiqueta (modelos)».
  (`hy41` exige CPU con AVX-512 — el E5-2620 v2 no la tiene — y quedó desinstalado.)
- Log del motor en vivo (auto-scroll) y actualización de estado cada 5 s.
- **Backups del stack desde la web**: crear y restaurar puntos de rollback
  (engine con compilaciones, strata, venvs, perfiles) con retención automática
  (ver [Backups](#backups-punto-de-rollback-del-stack)).

## Requisitos

- Python 3 (solo stdlib) y bash.
- `nvidia-smi` opcional: si no está, la fila de GPUs simplemente se omite.
- Un stack de motores compatible (ver [Estructura esperada](#estructura-esperada)):
  lanzadores tipo `run.sh` para engines strata y `engine-inkling2/run.sh` para ink2.

## Estructura esperada

Los valores por defecto de las variables de entorno asumen esta layout (fácil de
adaptar con `ENGINE_DIR` y `MODELS_ROOT`):

```
~/ai/
├── engine/Scream-P100/          # ENGINE_DIR
│   ├── modelctl.sh              # backend de start/stop/status
│   ├── run.sh                   # lanzador genérico de engines strata
│   ├── engine-inkling2/run.sh   # lanzador de ink2 (positional: DATA CTX PORT)
│   └── .modelctl/               # estado y logs (PID, nombre activo, *.log)
└── models/                      # MODELS_ROOT — aquí se descubren los modelos
    ├── edge0/                   #   profile.json + model.json + models/*.gguf
    ├── flash-next/
    ├── ink2/                    #   model.json + GGUF + venv (sin profile.json)
    └── qwen4-35b/
```

## Instalación y arranque

```bash
git clone https://github.com/BestiaStudioDeveloper/strata-model-switcher
cd strata-model-switcher

# Opcional: adaptar rutas a tu máquina
export ENGINE_DIR="$HOME/ai/engine/Scream-P100"
export MODELS_ROOT="$HOME/ai/models"

python3 web_switcher.py          # http://127.0.0.1:8090 (solo esta máquina)
```

Para abrirlo a la LAN **hay que poner token** (obligatorio por diseño):

```bash
export BIND_HOST=0.0.0.0                          # o la IP concreta de la interfaz
export UI_TOKEN="$(openssl rand -hex 24)"         # guárdalo en un gestor de claves
python3 web_switcher.py                           # pide ?t=<token> al abrir la web
```

Para dejarlo corriendo tras un reboot (ejemplo con systemd-user):

```bash
mkdir -p ~/.config/systemd/user
cat > ~/.config/systemd/user/strata-switcher.service <<'EOF'
[Unit]
Description=Strata Model Switcher
After=network.target

[Service]
WorkingDirectory=/path/a/strata-model-switcher
ExecStart=/usr/bin/python3 web_switcher.py
Restart=on-failure

[Install]
WantedBy=default.target
EOF
systemctl --user enable --now strata-switcher
```

### Variables de entorno

| Variable | Por defecto | Efecto |
|---|---|---|
| `UI_PORT` | `8090` | Puerto de la web del switcher |
| `BIND_HOST` | `127.0.0.1` | Interfaz de escucha de la web (si no es loopback, `UI_TOKEN` es obligatorio) |
| `UI_TOKEN` | vacío (sin auth) | Clave de acceso a la web: cookie HttpOnly tras `/?t=<token>`, o header `X-UI-Token` |
| `UI_NO_AUTH` | vacío (no permitido fuera de loopback) | `1` permite `BIND_HOST` no loopback **sin** token: solo en redes que consideres confiables; el arranque avisa por log |
| `PORT` | `8080` | Puerto del API del motor |
| `ENGINE_HOST` | `127.0.0.1` | Host del API del motor |
| `ENGINE_DIR` | `~/ai/engine/Scream-P100` | Carpeta del motor (modelctl, run.sh) |
| `MODELCTL` | `$ENGINE_DIR/modelctl.sh` | Path del backend bash |
| `MODELCTL_STATE_DIR` | `$ENGINE_DIR/.modelctl` | Carpeta de estado/logs |
| `MODELS_ROOT` | `~/ai/models` | Carpeta donde se descubren modelos |
| `CTX` | `256k` | (solo ink2) contexto al arrancar |
| `M5N_CTX` | `131072` | (solo m5n) contexto del servidor m5n al arrancar |
| `MG_CTX` | `262144` | (solo mg) contexto del servidor mg al arrancar (hasta 1048576) |
| `BOOT_MODEL` | `edge0` | Modelo de arranque si no hay fichero `boot_model` ni se elige en la web |
| `NET_IFACE` | (auto) | Interfaz de la tarjeta «Red»; por defecto, la de la ruta por defecto |
| `BACKUP_DIR` | `~/ops/backups/switcher-web` | Carpeta donde el panel «Backups» guarda los backups |
| `BACKUP_KEEP` | `5` | Cuántos backups conservar (el más nuevo primero; `0` = todos) |
| `STRATA_DIR` | `~/ai/strata-v0.2.9` | Checkout de Strata que se incluye en los backups |

## Descubrimiento automático de modelos

El switcher y `modelctl.sh` escanean `MODELS_ROOT` **en cada petición** (la UI
refresca cada 5 s), así que un modelo nuevo aparece solo con crear su carpeta:

```bash
mkdir ~/ai/models/mi-modelo
# ... colocar el GGUF y su profile.json del motor ...
# opcional: model.json para que la tarjeta salga bonita
```

Reglas de detección:

1. Una carpeta de `MODELS_ROOT` es un modelo si tiene **`model.json`** o
   **`profile.json`** (cualquier otra carpeta se ignora).
2. El **`id`** es `model.json → id`, o si no, el nombre de la carpeta.
   `modelctl.sh start <id>` resuelve el id buscando en todos los `model.json`.
3. El modelo está **listo** (`Activar` habilitado) si:
   - tiene `ready_paths` en `model.json` → existen todas esas rutas
     (absolutas o relativas a la carpeta del modelo), o
   - si no, existe `profile.json` dentro.
4. Si no hay `model.json`, la tarjeta se muestra con nombre de carpeta y
   el tamaño se calcula sumando los GGUF en disco.

### Campos de `model.json`

| Campo | Obligatorio | Descripción |
|---|---|---|
| `id` | no | Identificador para `modelctl.sh` (por defecto, nombre de carpeta) |
| `name` | no | Nombre que se muestra en la tarjeta |
| `engine` | no | `strata` (por defecto), `ink2`, `m5n` o `mg`. Controla **cómo** lo arranca `modelctl.sh` |
| `quant` | no | Cuantización mostrada bajo el nombre |
| `desc` | no | Descripción corta de la tarjeta |
| `chips` | no | Lista de etiquetas (ctx, RAM, tok/s, motor…) |
| `size_gb` | no | Tamaño nominal; si falta o es 0, se suma el GGUF real en disco |
| `ready_paths` | no | Rutas que deben existir para marcar el modelo como listo |

Ejemplos en `templates/`: `model.strata.json` y `model.ink2.json`.

> **Nota strata:** si el `profile.json` del motor define `model_name` y
> `--max-context`, la tarjeta los usa como datos reales (el nombre real del
> modelo sale como primer chip).

## Vistas (elige cómo mostrar los modelos)

Con nueve o más modelos las tarjetas se acumulan en la pantalla. La UI trae
**cinco presentaciones** de los mismos datos y se elige desde el **selector de
vista** de la línea superior o desde la pestaña **«Vistas»**: una galería con
una previsualización en vivo de cada una y su botón *Usar esta vista*.

<img width="2112" height="1926" alt="image" src="https://github.com/user-attachments/assets/702954dd-a82e-46db-b108-5ebe88752b8f" />

*La pestaña «Vistas»: galería con la previsualización en vivo de cada presentación.*

| Vista | `id` | Para qué sirve |
|---|---|---|
| **Tarjetas** (por defecto) | `cards` | La vista clásica: descripción, chips y tiempos de carga por modelo. |
| **Agrupada por motor** | `grouped` | Las tarjetas partidas en secciones **plegables** por motor (strata, ink2, m5n, mg); clic en la cabecera para plegar/desplegar. |
| **Agrupada por almacenamiento** | `storage` | Las tarjetas partidas en secciones **plegables** por la unidad donde viven los pesos (NVMe primero, luego HDD y red); cada tarjeta lleva su chip 💾 con disco, montaje y modelo. |
| **Tabla compacta** | `table` | Una fila por modelo (nombre, motor, estado, chips, unidad 💾, tamaño y acciones): muchísimos modelos sin apenas scroll. |
| **Mini** | `mini` | Nombre, estado, unidad 💾 y botón por línea: lo mínimo para cambiar de modelo en segundos. |

La vista elegida se **guarda en el servidor** — `$MODELCTL_STATE_DIR/ui_view`
(una sola línea con el `id`) —, así que es la misma en todos los navegadores y
equipos, y llega en el campo `view` de `/api/state`. Un valor desconocido en el
fichero vuelve a `cards`. También se puede fijar a mano, sin web:

```bash
echo table > ~/ai/engine/Scream-P100/.modelctl/ui_view
```

## Tiempos de carga

Cada vez que una carga termina (el API del motor pasa a `loaded: true`), el
switcher mide cuánto ha durado y lo guarda en `$MODELCTL_STATE_DIR/load_times.json`:

```json
{
  "qwen4": {"ts": 1796636859.0, "dur": 302.5, "session": 1796636556.5}
}
```

- `dur`: segundos que duró la última carga completa; `ts`: cuándo terminó;
  `session`: marca de la sesión de carga ya cerrada (evita re-grabaciones).
- Tarjeta **inactiva**: `última carga: <dur> · hace <ts>` — es la estimación
  de cuánto tardará al activarla. El modal *Activar* la muestra igual.
- Tarjeta **cargando**: `cargando hace X · quedan ~Y`; el ETA resta lo
  transcurrido de la última medida de ese modelo (sin histórico solo sale
  el tiempo transcurrido).
- Si el arranque se hizo **desde la web**, la hora de inicio es exacta; si se
  lanzó por CLI (`modelctl.sh start ...`), se aproxima con la primera
  observación del modelo arrancando (error ~5 s, el ritmo de refresco de la UI).
- El histórico persiste entre reinicios del switcher (bórralo para empezar de
  cero). La primera carga tras un reboot (cache fría, la más lenta) también
  queda registrada: es la que mejor representa el peor caso.

## Modelo de arranque

Al arrancar o reiniciar el servicio systemd, el switcher carga el modelo que
esté marcado en **`$MODELCTL_STATE_DIR/boot_model`** (una sola línea con el id,
p. ej. `edge0`). Si el fichero no existe o está vacío se usa `edge0` (o el valor
de la variable `BOOT_MODEL`).

**Elegirlo desde la web:** cada tarjeta tiene el botón **`arranque`** (con un ★
en la que esté activa). Pulsarlo guarda ese modelo y el marcador de cabecera
`arranque: <id>` lo confirma. El cambio se aplica **al próximo arranque del
servicio** — no deja ese modelo cargado en el motor ya en marcha (para eso usa
`Activar`).

**Elegirlo por fichero** (sin web):

```bash
echo flash-next > ~/ai/engine/Scream-P100/.modelctl/boot_model
```

**Conectarlo al arranque** es un cambio *una vez* en la unidad systemd: sustituir
el `modelctl.sh start edge0` fijo del `ExecStartPost` por el wrapper `boot_model.sh`
(que lee el fichero elegido). A partir de ahí cambiar el modelo es solo pulsar el
botón en la web o editar el fichero:

```bash
sudo tee /etc/systemd/system/strata-switcher.service.d/boot-model.conf >/dev/null <<'EOF'
[Service]
# Sustituye el "modelctl.sh start edge0" fijo por el wrapper que lee
# el modelo elegido en .modelctl/boot_model (selector en la web).
ExecStartPost=
ExecStartPost=/bin/sleep 3
ExecStartPost=/home/david/ai/engine/Scream-P100/boot_model.sh
EOF
sudo systemctl daemon-reload
sudo systemctl restart strata-switcher
```

> `ExecStartPost=` (vacío) limpia primero la lista del unit principal para que
> el antiguo `start edge0` no se acumule con el nuevo.

Si el modelo elegido no existe al arrancar, `boot_model.sh` hace *fallback* a
`edge0` para que el servicio nunca quede sin motor.

**Arranque idempotente:** si el modelo elegido ya está `ACTIVE` cuando el
servicio arranca, `boot_model.sh` lo deja estar y no lo relanza (`--dry-run`
imprime la decisión sin actuar). Reiniciar la web no corta el motor — ver
[Reiniciar la web sin cortar el motor](#reiniciar-la-web-sin-cortar-el-motor).
Para forzar una recarga del mismo modelo usa *Activar*.

## Ventiladores BMC

La BMC de Supermicro (X9SRE) expone tres modos de ventilador por IPMI y el
switcher los controla desde una tarjeta de la barra superior: **una línea por
ventilador**, cada una con

- un **desplegable de conector de placa** — qué conector sigue esa línea
  (FAN 1-4 o FAN A); si el conector elegido ya lo sigue otra línea, las dos
  filas se **intercambian** (no se duplican),
- las **RPM en vivo** de ese conector (SDR de la BMC),
- un **desplegable de objetivo**:
  - `Auto (GPU)` — curva de 3 niveles por la
    temperatura máxima de las GPUs (`nvidia-smi`, histéresis 3 °C: <55 °C →
    Optimal, <70 °C → Standard, ≥70 °C → Full; umbrales editables),
  - `Auto (CPU)` — la misma curva pero con la **temperatura de CPU** del sensor
    BMC (por defecto <50 °C → Optimal, <65 °C → Standard, ≥65 °C → Full;
    `cpu_optimal_below` / `cpu_standard_below`),
  - o un **% fijo** (30 % → Optimal, 50/75 % → Standard, 100 % → Full).

El **modo BMC efectivo satisface al ventilador más exigente**: es el MÁXIMO de
los modos que pide cada fila (su % fijo mapeado, su curva de GPU o su curva de
CPU). Un daemon (ciclo 10 s) aplica el modo y, al arrancar el servicio,
se **re-aplica** el efectivo (el BMC lo pierde si se resetea o corta la
alimentación). Las líneas se **siembran solas** con los ventiladores conectados
que detecte el SDR, y los que se conecten después **añaden fila automáticamente**
(p.ej. los ventiladores de GPU al montarlos).

**Tope nocturno**: dentro de la ventana `night` (por defecto **22:00-08:00**,
configurable; cruza medianoche) el modo efectivo **no puede pasar de
`night.cap`** (por defecto `standard`) aunque algún ventilador lo pida más
alto. Motivo, medido el 2026-12-23: `full` lleva el ventilador de alto flujo
de FAN A a **6900 RPM** (mucho ruido de noche), mientras `standard` ≈ **3900
RPM** y `optimal` ≈ 4050 — el tope por defecto deja el ruido nocturno en
~4000 RPM. FAN 4 (chasis): 1950 / ~1200 / 1275 RPM en full / standard /
optimal. El tope se aplica a TODAS las filas (también a los % fijos).

**Esta BMC no tiene duty PWM por ventilador ni por zona** (verificado en banco
el 2026-12-22 con fw 3.50: `0x30 0x70 0x66` rechazado con `0xcc` en todos los
formatos; `0x30 0x91 0x5A` aceptado pero sin efecto; los modos `0x03`/`0x04`
no existen). Solo hay tres modos globales: `standard=0x00` (curva térmica
CPU/PCH), `full=0x01` (100 %) y `optimal=0x02` (~30 %); los % fijos se mapean
al modo más próximo y el RPM real lo marca la BMC.

La configuración vive en `$MODELCTL_STATE_DIR/fan_config.json`:

```json
{"enabled": true,
 "slots": [{"connector": "FAN 4", "target": "auto"},
           {"connector": "FAN A", "target": "autocpu"}],
 "optimal_below": 55.0, "standard_below": 70.0, "hysteresis": 3.0,
 "cpu_optimal_below": 50.0, "cpu_standard_below": 65.0,
 "night": {"start": "22:00", "end": "08:00", "cap": "standard"}}
```

`target` es `auto`, `autocpu` o `"30"|"50"|"75"|"100"`. Con `enabled: false`
el daemon no toca nada; con `night.cap` ausente o inválido no hay tope. La
API: `cmd=set_fan_slot&index=<n>&connector=<FAN x>|target=<v>`,
`cmd=set_fan&fan_enabled=<0|1>` (más `fan_mode` legado) y el campo `fans` de
`/api/state` (incluye `slots` y `night`). Las claves legadas `mode`/`manual`
se ignoran.

### Requisito: sudoers

La web corre como `david` y `/dev/ipmi0` es de root, así que `ipmitool` se
invoca con `sudo -n` mediante **`/etc/sudoers.d/supermicro-fans`**
(NOPASSWD, solo los comandos exactos: lectura y fijado de modo + SDR Fan +
SDR Temperature — sin esta última, la temp de CPU salía `null` de forma
intermitente según pillara un ticket sudo en caché).

> **Trampa**: en `/etc/sudoers` el `@includedir /etc/sudoers.d` debe ser la
> **última** línea — sudo aplica la **última** regla que coincide, y un
> `david ALL=(ALL) ALL` colocado después del include anula las reglas
> NOPASSWD con «a password is required» (así fallaba el `sudo -n` desde la
> web; reordenado el 2026-12-23, backup `/etc/sudoers.bak-fans-*`).

## Reiniciar la web sin cortar el motor

El motor (`server.py` + `strata-split-2` + `strata-vision`) lo lanza
`modelctl.sh` como proceso hijo de la web, así que acaba en el mismo cgroup
de la unidad `strata-switcher.service`: con el `KillMode=mixed` por defecto,
un `systemctl restart` lo mataba junto con la web (y cortaba los chats en
curso). Dos cambios separan sus ciclos de vida:

1. **Drop-in [`systemd/kill-mode.conf`](systemd/kill-mode.conf)**
   (`KillMode=process`): al parar o reiniciar la unidad, systemd señala SOLO
   al proceso principal (la web); el resto del cgroup — el motor — se queda.
2. **`boot_model.sh` idempotente**: si el modelo de arranque ya está
   `ACTIVE`, el `ExecStartPost` no lo relanza.

Con los dos, `sudo systemctl restart strata-switcher` reinicia solo la web
(~5 s): el motor sigue sirviendo y los chats no se cortan. Desplegar código
web nuevo deja de ser un evento disruptivo.

```bash
sudo cp systemd/kill-mode.conf /etc/systemd/system/strata-switcher.service.d/
sudo systemctl daemon-reload                 # no hace falta reiniciar el servicio
systemctl show strata-switcher -p KillMode   # -> KillMode=process
```

A tener en cuenta:

- `systemctl stop strata-switcher` **también deja el motor vivo**: seguirá
  sirviendo `:8080` (como proceso huérfano). Para pararlo, usa *Detener* en
  la web o `modelctl.sh stop`.
- Si la web no llega a arrancar (p.ej. un error de sintaxis en código nuevo),
  el motor seguirá sirviendo `:8080`: la API sobrevive aunque caiga la UI.
- Reiniciar ya **no** recarga el modelo: para aplicar cambios de un perfil,
  usa *Activar* sobre ese modelo.

## Backups (punto de rollback del stack)

El panel **«Backups»** (debajo de las tarjetas de modelos) crea y restaura
puntos de rollback del stack de trabajo sin terminal:

- **Crear backup** (~1 min, job en background; el motor puede seguir sirviendo):
  comprime en `BACKUP_DIR/backup_<ts>/` una copia del estado completo:
  - `ENGINE_DIR` entero — código, `.git` (rama y commits locales), compilaciones
    `build*/`, scripts desplegados y `.modelctl/`;
  - `STRATA_DIR` entero — servidor Strata, `.venv` y `build-vision`;
  - el repo del switcher (esta carpeta, con su `.git`);
  - por modelo: `profile.json*`, `model.json` y `venv/` (ink2);
  - `meta.json` (SHAs git, modelos, fecha), la unidad systemd + drop-ins (de
    referencia) y un `git bundle --all` del engine (copia portátil del repo).

  **Los pesos de los modelos (GGUF) NO se incluyen**: son enormes y
  re-descargables con verificación SHA-256 (`setup.sh`). Cada backup ocupa
  ~250-500 MB según las compilaciones; se conservan los `BACKUP_KEEP` más
  recientes y se pueden borrar desde la propia web.

- **Restaurar** (modal de confirmación): detiene el motor (`modelctl.sh stop`),
  sobrescribe los árboles con el archive (`tar -xf … -C /`), borra el estado
  obsoleto (`active.pid`/`active.name`, para que un PID reutilizado no mate un
  proceso inocente al próximo arranque) y vuelve a arrancar el modelo de
  arranque del backup. El proceso web **nunca se para**: su código solo cambia
  en disco y rige en el próximo reinicio del servicio (como cualquier deploy).
  Si estás chateando por el modelo local, esa sesión se corta con el motor.

  Restaurar las unidades de `/etc/systemd/system` **no** lo hace la web (necesita
  sudo): cada backup guarda una copia en `systemd/` para restaurarlas a mano:

  ```bash
  sudo cp ~/ops/backups/switcher-web/<backup>/systemd/strata-switcher.service /etc/systemd/system/
  sudo cp -r ~/ops/backups/switcher-web/<backup>/systemd/strata-switcher.service.d /etc/systemd/system/
  sudo systemctl daemon-reload
  ```

**Qué pasa si algo sale mal a mitad de una restauración:** el job deja el error
en el panel y el log en `job.log`… el motor queda detenido; pulsa *Activar* en
cualquier modelo para recuperarlo, o restaura de nuevo desde un backup válido.

## `modelctl.sh` (backend)

```bash
modelctl.sh list               # ids de modelos descubiertos en MODELS_ROOT
modelctl.sh status             # ACTIVE <id> PID=... PORT=...  |  STOPPED
modelctl.sh start <id>         # detiene el actual y arranca el nuevo (setsid, log aparte)
modelctl.sh switch <id>        # igual que start
modelctl.sh stop               # mata el proceso del motor activo
```

El arranque se hace con `setsid` y redirección de log a
`$MODELCTL_STATE_DIR/<id>.log`, de modo que el motor sobrevive al switcher.

Lanzamiento por tipo de `engine`:

- `strata` (o sin `engine`): `cd $ENGINE_DIR && bash run.sh <dir-modelo> --host $HOST --port $PORT`
- `ink2`: `cd $ENGINE_DIR && bash engine-inkling2/run.sh <dir-modelo> ${CTX:-256k} $PORT`
  (su launcher toma argumentos posicionales y ya binda `0.0.0.0`)
- `m5n`: servidor propio OpenAI-compatible: `engine-m5n/serve/run_server.sh`
  con el GGUF MXFP4 + mmproj del modelo, alias `mistral5-nano` y
  contexto `${M5N_CTX:-131072}` (los expertos se anclan en RAM, ~52 GB)
- `mg`: servidor propio OpenAI-compatible: `engine-mg/serve/run_server.sh`
  con el GGUF Q4_K del modelo, alias `muse-glimmer-1.5` y contexto
  `${MG_CTX:-262144}` (el modelo entero vive en VRAM; hasta 1M de ctx cabe en las tarjetas)

## API HTTP del switcher

| Endpoint | Método | Descripción |
|---|---|---|
| `/` | GET | HTML de la UI (con estado inicial embebido) |
| `/api/state` | GET | JSON con modelos, estado del motor, CPU (`usage` %, `temp` °C del sensor BMC), RAM, GPUs (incl. `temp`), tiempos de carga (`last_load_dur`, `last_load_ts`, `load_elapsed`, `load_eta`), `storage` por modelo (unidad donde vive: `dev`, `mount`, `fs`, `label`, `path`), log, `view` (vista de la UI activa), `fans` (ventiladores BMC: modo BMC, RPM por conector, `cpu_temp`, `slots` y estado del daemon) y `backups` (job en curso + lista) |
| `/action` | POST | `cmd=stop`, `cmd=start&model=<id>`, `cmd=set_boot&model=<id>`, `cmd=set_view&view=<cards\|grouped\|table\|mini>`, `cmd=backup`, `cmd=restore&backup=<id>&confirm=yes`, `cmd=delete_backup&backup=<id>` o `cmd=set_fan_slot&index=<n>&connector=<FAN x>` / `cmd=set_fan_slot&index=<n>&target=<auto\|autocpu\|30\|50\|75\|100>`, `cmd=set_fan&fan_enabled=<0\|1>` (form-urlencoded). `set_boot` guarda el modelo de arranque (no lo carga ya); `set_view` guarda la vista de la UI; `restore` exige `confirm=yes` |

Ejemplo:

```bash
curl http://localhost:8090/api/state | jq '.models[] | {id, ready, running, is_boot, boot_model}'
curl -d 'cmd=start&model=qwen4' http://localhost:8090/action
curl -d 'cmd=set_boot&model=qwen4' http://localhost:8090/action   # carga qwen4 al reiniciar
curl -d 'cmd=set_view&view=table' http://localhost:8090/action    # cambia la vista de la UI (se persiste en el servidor)
curl -d 'cmd=set_fan_slot&index=0&target=100' http://localhost:8090/action   # ventilador 1 al 100% (Full)
curl -d 'cmd=set_fan_slot&index=0&target=auto' http://localhost:8090/action  # vuelve a la curva por temp de GPU
curl -d 'cmd=backup' http://localhost:8090/action                  # crea un backup (job ~1 min)
curl -d 'cmd=restore&backup=backup_20261217_090000&confirm=yes' http://localhost:8090/action
```

## Seguridad

- **La web escucha solo en `127.0.0.1` por defecto.** Si quieres exponerla a la
  LAN, `BIND_HOST` no loopback **exige** `UI_TOKEN`: el servidor se niega a
  arrancar sin clave. Autenticación por cookie HttpOnly (`/?t=<token>`) o
  header `X-UI-Token`. Solo en redes que consideres totalmente confiables
  puedes omitir el token con `UI_NO_AUTH=1` (explícito y avisado por log):
  cualquiera con acceso a la red podría activar/detener modelos.
- **POST `/action` valida el origen** (`Origin`/`Referer` contra `Host`):
  bloquea CSRF desde otras páginas.
- **El panel «Backups» hereda la auth de la web**: con `UI_NO_AUTH=1` en una
  interfaz LAN, cualquiera de la red puede crear/restaurar/borrar backups.
  Restaurar exige además `confirm=yes` y modal explícito en la UI, pero si
  expones la web sin token asume ese riesgo (o pon `UI_TOKEN`).
- **Los metadatos de `model.json` se escapan en el HTML** (nombre, desc, chips,
  id): un `model.json` malicioso no puede ejecutar JS en tu navegador.
- **`modelctl.sh` valida el nombre del modelo** antes de usarlo (rechaza
  `/` y comillas, y exige que el modelo exista) y lo pasa al subshell **por
  entorno**, nunca interpolado en código.
- El **API del motor (`:8080`) no tiene autenticación** — es el diseño de
  llama.cpp. Si `HOST=0.0.0.0`, cualquier host de tu red puede usar el modelo
  y consumir la GPU. Restringe con firewall si no es necesario:

  ```bash
  sudo iptables -A INPUT -p tcp --dport 8080 -s 192.168.0.0/24 -j ACCEPT
  sudo iptables -A INPUT -p tcp --dport 8080 -j DROP
  ```

## Troubleshooting

- **La carga tarda mucho.** Con cache de página caliente tarda ~1 min; tras un
  reboot (cache fría, disco HDD) puede tardar ~10 min. La duración real de tu
  última carga aparece en la tarjeta de cada modelo. Prewarm:
  `cat ~/ai/models/<modelo>/models/*.gguf > /dev/null` antes de cambiar.
- **Tarjeta con "falta setup".** Faltan las rutas de `ready_paths` o el
  `profile.json` (según el caso). Revisa el log de la tarjeta en el panel inferior.
- **`Activar` sale pero el motor no arranca.** El `id` debe resolverse: si la
  carpeta tiene otro nombre que tu `id` esperado, pon el `id` en `model.json`.
- **Puerto ocupado.** `UI_PORT=9000 python3 web_switcher.py`.
- **`Detener` no mata nada.** Si mataste el motor a mano, borra el PID
  obsoleto: `rm $MODELCTL_STATE_DIR/active.pid`.

## Licencia y autor

MIT — © 2026 [BestiaStudioDeveloper](https://github.com/BestiaStudioDeveloper)
