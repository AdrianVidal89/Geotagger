# GeoTagger

Aplicación web (Flask) para geoetiquetar, fechar, renombrar y organizar las
fotos guardadas en el NAS. Toda la escritura de metadatos se hace con
**ExifTool** (`-overwrite_original`), que reescribe únicamente los segmentos de
metadatos y copia los píxeles byte a byte: las fotos nunca se recomprimen.

## Carpeta de trabajo

La app trabaja sobre dos niveles:

| Concepto | Qué es | Cómo se fija |
|---|---|---|
| **Raíz del NAS** (`NAS_ROOT`) | Todo lo que el contenedor puede recorrer. Es el límite: no se puede salir de ahí. | Variable de entorno `NAS_ROOT`. Si no se indica, se usa el primer directorio que exista de `/nas`, `/share` o `/photos`. |
| **Carpeta de trabajo** | La raíz de la galería: la carpeta que se ve al abrir la app. | Desde la interfaz, botón **Cambiar**, junto a **Carpetas** en la columna izquierda. Se guarda en `settings.json`. También se puede fijar la inicial con `WORK_ROOT` (relativa a `NAS_ROOT`). |

Para poder navegar por más carpetas del NAS hay que **montarlas en el
contenedor**: el selector solo ve lo que está montado. Por ejemplo, montando
todos los recursos compartidos del NAS:

```sh
docker run -d --name geotagger \
  -p 5000:5000 \
  -v /share:/nas \
  -v /ruta/a/datos:/app/data \
  -e NAS_ROOT=/nas \
  geotagger
```

Con esa configuración, el botón **Cambiar** permite recorrer todo `/share` y
elegir cualquier carpeta como grupo de trabajo. Sin `NAS_ROOT`, y con solo
`/photos` montado, la app se comporta como antes: la galería se limita a esa
carpeta.


## Logotipo

<img src="static/icons/logo.svg" width="96" alt="GeoTagger">

Un pin de ubicacion cuya cabeza es el diafragma de una camara: geo + foto, en
los colores de los que sale la paleta de la interfaz. Sale en la pestana del navegador, en la cabecera y
al anadir la app a la pantalla de inicio del iPad o el iPhone (Safari o
Chrome: Compartir, "Anadir a pantalla de inicio"), donde se abre a pantalla
completa como una app. En Android/Chrome tambien se puede instalar.

Los iconos se generan, no se dibujan a mano:

    python3 tools/make_logo.py                  # SVG en static/icons/
    node tools/render_icons.mjs                 # PNG (Chromium de Playwright)

Si un iPad ya tenia la app en la pantalla de inicio con el icono viejo, hay que
quitarla y volver a anadirla: iOS guarda el icono al crear el acceso.

## Organizar

- **Nueva carpeta**: desde **Anadir** se crea una carpeta dentro de la
  que estes viendo, y tambien desde el propio selector de destino.
- **Mover o copiar**: con fotos seleccionadas, el selector de destino recorre la
  carpeta de trabajo (nunca puede salirse de ella) y permite crear la carpeta
  destino sobre la marcha. Mover es una operacion de sistema de archivos; copiar
  duplica el archivo byte a byte conservando sus fechas. En ninguno de los dos
  casos se abre ni se recodifica la imagen. Si en el destino ya hay un archivo
  con el mismo nombre, se anade un sufijo en vez de sobrescribirlo.
  Tambien desde el **visor**, con la foto abierta (boton de carpeta con flecha
  o tecla **M**): al moverla se pasa a la siguiente sin salir del visor, y la
  galeria se pone al dia al cerrarlo. El selector **recuerda la ultima carpeta
  de destino** (por carpeta de trabajo, en cada navegador) y se abre en ella;
  si se navega a otra, un boton "Ultima: ..." devuelve alli de un toque.

- **La galeria no pierde el sitio**: despues de mover, copiar, editar o subir
  fotos la carpeta se vuelve a cargar, pero el scroll vuelve a la misma foto (o
  a la siguiente, si esa es justo la que se ha movido) y se conservan los
  filtros. Al cerrar el visor, la galeria queda en la ultima foto que se vio.

## Rostros

El reconocimiento facial **no corre en el NAS**: lo hace un equipo Linux que
tiene montada por red la misma carpeta de fotos, y Geotagger solo importa el
resultado. Asi el NAS no carga con la IA.

1. El Linux analiza las fotos y genera un fichero `faces.json.gz` (formato
   `geotagger-faces`, ver [FACES.md](FACES.md)).
2. En **Ajustes -> Actualizar informacion de rostros** se elige ese fichero en
   el equipo y se sube. Geotagger lo fusiona en su indice.
3. Geotagger deja el estado fusionado en
   `<carpeta de trabajo>/.geotagger/faces.json.gz` (tambien se descarga con
   *Descargar estado*). El Linux lo lee en la siguiente pasada para analizar
   **solo** las fotos nuevas o cambiadas y mantener los ids de persona y los
   nombres puestos en Geotagger.

Mover, copiar, renombrar o borrar fotos desde Geotagger arrastra sus rostros.
Editar una foto cambia su fecha de modificacion, y el Linux la vuelve a
analizar (un recorte o un giro mueven las caras de sitio). El prompt para
montar el lado Linux esta en [PROMPT_LINUX_ROSTROS.md](PROMPT_LINUX_ROSTROS.md).

- **Incluir subcarpetas**: el boton *Subcarpetas* de la barra superior
  muestra, ademas de las fotos de la carpeta, todas las de sus subcarpetas a
  cualquier profundidad, en una sola rejilla (p. ej. en `2026`, las de todos
  los meses y dias). Cada tarjeta indica de que subcarpeta viene; filtros,
  estrellas, seleccion, mover, editar y descargar funcionan igual. Se saltan
  las carpetas ocultas y las del sistema del QNAP (`@Recycle`...). Tope de
  60.000 fotos por listado (variable `RECURSIVE_MAX`), suficiente para una
  biblioteca de backup entera: la rejilla solo dibuja las tarjetas que se ven
  y el listado viaja compacto (60.000 fotos son ~0,5 MB en gzip). El modo va
  en la URL (`#/2026?sub`) y cambiar de carpeta vuelve a la vista normal.
- **Favoritos con subcarpetas**: con *Subcarpetas* activo, la estrella guarda
  la carpeta en ese modo; en la lista lleva la marca *todo* y se abre ya con
  todas las fotos anidadas. Una misma carpeta puede estar dos veces (normal y
  con subcarpetas).

## Indice de metadatos

Leer el GPS de cada foto con ExifTool es proporcional al numero de archivos, y
un RAW tarda bastante en abrirse: con miles de fotos, abrir el mapa se hacia
esperar. Ahora hay un indice en SQLite (`/app/data/index.db`, dentro del volumen
de datos) que se mantiene en segundo plano:

- Cada foto se lee UNA vez. Solo se vuelve a leer si cambia su fecha o su tamano.
- El repaso corre en un hilo aparte y por lotes, asi que el mapa se abre al
  instante con lo que ya se sabe y se va completando solo mientras se mira.
- Se repasa al arrancar, cada 15 minutos, al cambiar la carpeta de trabajo y al
  subir fotos. Nunca dos repasos a la vez, y no se repite si acaba de hacerse.
- Las operaciones de la app actualizan el indice sin releer nada: al escribir GPS
  ya se conocen las coordenadas, mover o renombrar solo cambia la ruta de la
  fila, copiar la duplica y borrar la quita.
- El indice es una cache: si se borra el fichero, se reconstruye solo.

Ademas del mapa, el filtro **Sin GPS** se sirve del indice. Antes lanzaba un
proceso de ExifTool POR FOTO; con 3.000 fotos de prueba pasa de minutos a 0,09 s.

## Rendimiento en carpetas grandes

Con miles de fotos indexandose de fondo, la app se habia vuelto lenta. Lo que
la frenaba no era el repaso en si, sino cuatro cosas que se hacian por foto:

- **Un proceso de ExifTool por foto en cada lote.** Cambiar la fecha o el GPS de
  una seleccion arrancaba un proceso por archivo. Ahora se manda un solo
  comando con todas las fotos del lote (de 200 en 200). Solo si el lote no
  actualiza exactamente los archivos esperados se repite una a una, para poder
  decir cual fallo. Un desplazamiento de fecha NO se reintenta nunca: se
  releen las fechas del lote y se compara, porque repetirlo desplazaria dos
  veces las que si funcionaron.
- **La cache de miniaturas no se limpiaba.** El nombre del fichero era
  `md5(ruta + fecha + formato)` pero al borrar se buscaba por `md5(ruta)`: no
  coincidia nunca, asi que no se borraba nada y la carpeta crecia sin limite;
  encima se recorria entera en cada operacion (21 ms por foto con 8.000
  ficheros). Ahora el nombre empieza por el hash de la RUTA, las miniaturas se
  reparten en 256 subcarpetas y borrar las de una foto mira solo la suya.
- **Se releia con ExifTool lo que el indice ya sabia.** Abrir una foto o
  renombrar lanzaba procesos para leer GPS y fecha. Ahora se sirven del indice
  siempre que la foto no haya cambiado (misma fecha y tamano), y las
  operaciones anotan en el indice lo que acaban de escribir en vez de marcar la
  foto para releerla.
- **Los nombres de lugar se consultaban una y otra vez.** Nominatim obliga a
  esperar un segundo entre peticiones, y se agrupaba por 11 metros: casi una
  consulta por foto. Ahora se agrupa por ~1,1 km (a ese zoom el nombre es el
  del pueblo o barrio) y se guardan en la base para siempre. Si la red falla,
  se deja de intentar en el resto del lote en vez de esperar por cada foto.

Ademas, cada hilo de Flask (uno por peticion) abria su propia conexion SQLite;
ahora se comparte una sola. El repaso de fondo lee con `-fast2` (corta en
cuanto tiene los metadatos, sin leerse el archivo entero) y descansa entre
lotes para no comerse el disco mientras se trabaja.

### PNG grandes

Escribir metadatos en un PNG grande cuesta mucho mas que en un JPEG, y no es
por el disco: copiar el archivo entero tarda 0,02 s, pero ExifTool lo recorre
en Perl a unos 10 MB/s. Un PNG de 18 MB cuesta 1,8 s frente a 0,33 s de un
JPEG de 30 MB, que es MAS grande. Da igual el modo de escritura
(`-overwrite_original`, en sitio o a un archivo nuevo): los tres tardan lo
mismo.

Eso es tiempo de CPU, y el tiempo de CPU si se reparte: un lote grande se
divide entre varios procesos de ExifTool (uno por nucleo, hasta cuatro). Ocho
PNG de 18 MB pasan de 14,8 s a 3,6 s. Solo se reparte cuando el lote pesa mas
de 24 MB; con fotos normales una sola llamada ya va en decimas y arrancar mas
procesos no aporta nada.

Medido sobre una carpeta de 2.700 fotos:

| Operacion | Antes | Ahora |
|---|---|---|
| Abrir una foto (GPS y fecha) | 0,19 s | 0,00 s |
| Cambiar la fecha a 20 fotos | 5,79 s | 0,33 s |
| Poner GPS a 20 fotos | 4,6 s | 0,25 s |
| Renombrar 20 fotos por EXIF | 39 s | 0,01 s |
| Filtro Sin GPS | minutos | 0,01 s |

## Fotos grandes (25-40 MB): memoria y fluidez

Con fotos normales todo iba bien, pero al abrir una carpeta de JPEG de 25-40 MB
(48 Mpx) la app se comia la RAM del NAS y el visor se arrastraba. La foto no
tenia nada de malo: el problema era que se descomprimia ENTERA una y otra vez
para cosas que no necesitan esa resolucion. Un JPEG de 48 Mpx ocupa 144 MB por
copia en memoria y casi un segundo solo en abrirse, y la app llegaba a tener
varias copias vivas a la vez.

- **La vista previa se giraba ANTES de reducirla.** Aplicar la orientacion EXIF
  obliga a descomprimir la foto entera y ademas deja otra copia girada: 384 MB
  para acabar generando una imagen de 2048 px. Reduciendo primero y girando
  despues el resultado es el mismo (el recuadro es cuadrado, y esta comprobado
  con las ocho orientaciones EXIF) y baja a 99 MB.
- **No se le pedia al decodificador que entregara menos.** JPEG sabe
  descomprimir a 1/2, 1/4 u 1/8 casi gratis (`draft`), que es de sobra para una
  miniatura o una vista previa. Ahora se pide siempre.
- **El editor descomprimia la foto entera para leer dos numeros.** Al pulsar
  "Editar" se pedia el tamano real: 1,7 s y 380 MB cada vez. El ancho y el alto
  estan en la cabecera del archivo; ahora es instantaneo.
- **Nada limitaba cuantas fotos se abrian a la vez.** Flask atiende cada
  peticion en su propio hilo, asi que ocho previsualizaciones simultaneas eran
  ocho descompresiones simultaneas: 2,7 GB de pico en un NAS que tiene 3,7 GB.
  Ahora hay un tope (los nucleos menos uno) y el techo de memoria es
  predecible. Ademas, si dos peticiones piden la misma foto a la vez, se genera
  una sola vez y la segunda aprovecha la cache.
- **La memoria liberada no volvia al sistema.** El asignador de C guarda una
  reserva por hilo, asi que el contenedor se quedaba "ocupando" cientos de MB
  que ya no usaba. Ahora se devuelve al terminar cada foto
  (`MALLOC_ARENA_MAX=2` en el Dockerfile y `malloc_trim`).
- **Enfocar mantenia seis copias de la foto vivas a la vez.** El desenfoque,
  las dos mascaras y los resultados intermedios encadenados en una sola linea
  seguian todos en memoria. Soltandolos en cuanto sobran caben cuatro donde
  antes seis, y el resultado es identico al pixel.
- **El ZIP de una descarga se armaba en memoria.** Cuatro fotos eran 155 MB
  retenidos hasta que el navegador terminara de bajarlo. Ahora se monta en
  disco y se sirve segun se descarga: 43 MB de memoria para el mismo ZIP.
- Los archivos de cache se escriben ahora de una sola vez (a un temporal y
  luego rename), para que otra peticion no pueda encontrarse uno a medias.

Medido con un JPEG de 8000x6000 (38 MB) en una maquina de 4 nucleos:

| Operacion | Antes | Ahora |
|---|---|---|
| Abrir la foto en el visor | 1,48 s / 419 MB | 0,82 s / 130 MB |
| Ocho fotos a la vez (galeria) | 5,06 s / 2.983 MB | 2,43 s / 294 MB |
| Pulsar "Editar" (tamano real) | 0,71 s / 416 MB | 0,00 s / 49 MB |
| Sugerir ajustes (auto niveles) | 0,84 s / 416 MB | 0,37 s / 54 MB |
| Guardar una edicion | 6,05 s / 1.148 MB | 5,16 s / 965 MB |
| Descargar 4 fotos en ZIP | 155 MB en memoria | 43 MB |

Guardar una edicion sigue costando lo que cuesta: ahi SI hace falta la foto
entera, porque es lo que se va a escribir en el disco.

### Miniaturas por adelantado

Arreglado lo anterior, abrir una carpeta POR PRIMERA VEZ seguia siendo lento, y
por un motivo que no tiene arreglo: descomprimir un JPEG de 40 MB cuesta 0,35 s
y no se puede bajar. No es cuestion de resolucion -pedir 1/8 tarda lo mismo que
pedir 1/4, porque el grueso es recorrer los 40 MB de datos comprimidos- ni de
disco (leer el archivo son 0,025 s). Sesenta fotos asi son ocho segundos
mirando huecos grises. La segunda vez son 0,1 s, porque ya estan en la cache.

Asi que lo que se ha quitado no es el coste, es la espera: al listar una
carpeta, unos hilos de fondo van generando las miniaturas que falten en el
MISMO ORDEN en que se ven. Mientras se mira la primera pantalla, el resto se
va haciendo solo. Para no estorbar en un NAS que comparte sitio con otros
contenedores:

- se dejan siempre menos hilos de fondo que turnos de decodificacion, asi que
  al usuario nunca le toca esperar a que se libere una plaza;
- el fondo se aparta en cuanto hay una peticion del usuario en marcha;
- se para en seco al cambiar de carpeta, y no pasa de 600 fotos;
- solo lo pide la galeria (`prefetch=1`), no el selector de carpeta de destino,
  que solo ensena carpetas.

| Carpeta de 60 fotos de 38 MB | Antes | Ahora |
|---|---|---|
| Abrirla y bajar hasta el final | 7,7 s | 0,1 s |
| `/api/browse` (responde y sigue) | 0,002 s | 0,002 s |
| Una miniatura suelta con el fondo trabajando | — | 0,36 s |

### Carpetas grandes abiertas por primera vez

El pre-generado de arriba es timido a proposito (se aparta mientras el usuario
hace algo y para en 600 fotos), asi que bajar rapido por una carpeta de un ano
entero que nunca se habia abierto era ir a tirones. Ahora:

- **Ventana "Preparando miniaturas"**: si al abrir una carpeta faltan 60 o mas
  miniaturas (el listado lo dice, mirando solo si existe el fichero de cache:
  ~20 ms con 3.000 fotos), sale una barra de progreso con lo que falta y el
  tiempo estimado. Mientras esta a la vista el servidor usa todos sus turnos de
  decodificacion sin apartarse, porque el usuario esta esperando. "Seguir en
  segundo plano" la reduce a una pastilla con el porcentaje (pulsandola vuelve)
  y el trabajo se aparta cuando el usuario pide algo, pero sigue hasta el final
  aunque se cambie de carpeta. Solo se hace una vez: despues solo se preparan
  las fotos nuevas o editadas.
- **La vista previa que traen las camaras**: los JPEG de Canon, Nikon, Sony,
  Fuji... llevan dentro una copia de ~1.600 px (MPF). Para la miniatura se usa
  esa: 18 ms en vez de 197 ms en un JPEG de 24 Mpx, con el mismo resultado.
  Solo si el propio MPF la declara "miniatura grande" y es en color: los
  moviles (iPhone, Pixel, Samsung) guardan ahi tambien el "gain map" del HDR,
  una imagen gris con la misma forma que la foto, y usarla dejaba miniaturas
  en blanco y negro. Al arrancar, un repaso UNICO de fondo (solo cabeceras)
  borra las miniaturas que se hicieron asi para que se rehagan bien, y la URL
  de las miniaturas lleva una version (`t=`) para que el navegador no siga
  ensenando las que tenia guardadas.
- **Lo que se ve, primero**: la cola de carga del navegador solo guarda las
  tarjetas que estan en pantalla; las que se pasan bajando rapido salen de ella,
  asi que al pararse se cargan ya las de ese punto.

Con las miniaturas ya hechas, bajar por una carpeta de 4.000 fotos seguia
yendo lento. No era el servidor (2 ms por miniatura) sino el navegador:

| Al parar el scroll en una carpeta de 4.000 fotos | Antes | Ahora |
|---|---|---|
| Hasta ver las miniaturas de la pantalla | 300-600 ms | 2-6 ms |
| Trabajo del navegador durante el scroll | 4,8 s | 1,2 s |
| Elementos en la pagina | 82.000 | ~12.000 |

- **Miniaturas en lote**: una peticion por miniatura topaba con las 6
  conexiones del navegador y con el coste de cada peticion en la CPU del NAS.
  Ahora las de pantalla se piden juntas a `/api/thumbs/batch` (48 en 11 ms en
  vez de ~155 ms). El lote solo lee lo que ya esta en la cache; las que falten
  se piden sueltas y se generan como siempre.
- **Rejilla virtual**: solo existen las tarjetas cercanas a la pantalla (unas
  pocas filas por encima y por debajo); el resto lo ocupan dos separadores
  con su altura. Que filas se ven sale de una cuenta, porque la rejilla es
  regular. Las miniaturas ya vistas se guardan en memoria y, al volver a una
  zona, salen al instante sin pedir nada.
- Fuera lo que el navegador repintaba o comprobaba en cada cuadro: el
  "shimmer" animado de los huecos (seguia animandose debajo de las fotos), el
  `will-change` de cada imagen (una capa por foto), el fundido al aparecer
  (cada uno rehacia las capas de toda la pagina), el `content-visibility`
  por tarjeta (Chrome lo implementa con un observador por elemento) y dos
  iconos SVG por tarjeta que solo hacen falta si la miniatura falla.
- Al recortar la cache por tamano se tiran antes las vistas previas (grandes)
  que las miniaturas (~8 KB), para que lo preparado no se pierda.


### Deshacer una edicion (original guardado)

Editar una foto la sobrescribe, por diseno: la galeria, Fotos de Apple o el
visor del NAS ven ya la version buena. Para poder volver atras:

- **Antes de la primera edicion** (editor, "Auto restaurar" o un giro) se
  guarda el archivo original, byte a byte, en un almacen oculto. Una sola copia
  por foto, por muchas veces que se edite; tambien se apunta cada ajuste
  aplicado (historial).
- En el visor, las fotos editadas muestran el boton **Restaurar original**
  (icono de reloj). Devuelve la foto a como era, pero conserva el GPS, la fecha
  y las estrellas que se le pusieran despues.
- La copia sigue a la foto si se renombra o se mueve desde la app. Se borra al
  restaurar o al eliminar la foto.
- Si no se puede guardar la copia (disco lleno, permisos), la edicion no se
  hace y la foto queda intacta.

Guardar solo los ajustes no bastaria: al guardar, los pixeles se recortan y se
recomprimen, y el original no se puede reconstruir a partir de ellos.

El almacen es `.geotagger_originales/` dentro de la carpeta de trabajo que haya
la primera vez (en la misma unidad que las fotos, asi entra en las copias de
seguridad del NAS). Su ruta queda guardada en los ajustes: cambiar despues de
carpeta de trabajo no lo mueve. Se puede fijar con `ORIGINALS_DIR`. Ocupa lo
mismo que las fotos editadas, no toda la fototeca.

### Linea de tiempo (saltar a un año, mes o dia)

En carpetas grandes ordenadas por fecha ("Más recientes" o "Más antiguas"), la
barra de scroll se sustituye por una linea de tiempo como la de Google Fotos /
Fotos de Apple:

- En el borde derecho aparecen los años y, si caben, los meses.
- Arrastrando el tirador se recorre la carpeta y una burbuja indica el dia
  exacto (p. ej. "11 mar 2022") de la fila que queda arriba.
- Tocar un año o un mes salta directamente a su primera foto.
- Se oculta sola si la carpeta cabe en unas pocas pantallas o si se ordena por
  nombre o estrellas (ahi las fechas no siguen un orden).

### Miniaturas despues de editar

Las miniaturas y vistas previas se sirven como inmutables (30 dias en la cache
del navegador). La URL llevaba version solo durante la sesion en que se
editaba: al recargar la pagina, o en otro dispositivo, volvia la miniatura de
antes de editar. Ahora la URL lleva la fecha del archivo, que cambia al
guardar, asi que la foto editada se ve como es en todas partes.

### Tope de la cache

Las miniaturas son pequenas (unos 8 KB) pero las vistas previas no (de 50 KB a
casi 1 MB), y hasta ahora nada las borraba nunca: solo se tiraban las de una
foto cuando esa foto cambiaba. Una biblioteca grande vista foto a foto podia
dejar varios GB en el volumen del NAS creciendo para siempre.

Ahora hay dos topes, cada uno para lo suyo:

- `THUMB_CACHE_MAX_MB` (por defecto 1024): lo grande, vistas previas y copias
  del editor.
- `THUMBS_MAX_MB` (por defecto 8192, unas 500.000 fotos): las miniaturas de
  la galeria.

Al pasarse de un tope se tiran las menos usadas de ese monton hasta bajar al
85%. Son ficheros regenerables: no se pierde nada, la siguiente vez se
vuelven a hacer. El repaso va en segundo plano, como mucho cada media hora.

**Por que dos topes.** Antes compartian uno de 1 GB, y una biblioteca de
60.000 fotos son ~1 GB solo de miniaturas: al terminar el barrido inicial el
repaso tiraba las mas antiguas (las de las fotos mas recientes, las primeras
que se preparan) y la galeria las volvia a "generar" aunque ya estuvieran
hechas.

**Lo que ya no tira miniaturas.** Poner GPS, cambiar la fecha, renombrar,
mover o copiar no cambia el aspecto de la foto, asi que sus miniaturas,
vista previa y copia del editor se llevan a la clave nueva (ruta + fecha del
archivo) en vez de borrarse. Antes, geolocalizar 500 fotos obligaba a
decodificar otra vez las 500. Solo se tiran al editar pixeles o girar.

### La miniatura diminuta (el truco de Google Photos)

Google Photos no va rapido solo porque sus miniaturas vuelen: va rapido porque
**nunca ensena un hueco gris**. Dentro del propio listado manda una version
minuscula de cada foto, que el navegador pinta borrosa al instante, y encima de
ella va apareciendo la miniatura de verdad. La rejilla esta llena desde el
primer fotograma aunque las miniaturas tarden.

Aqui sale practicamente gratis, porque casi todas las fotos de camara o de
movil llevan YA una miniatura de 160x120 incrustada en su EXIF y el repaso del
indice recorre todos los archivos con ExifTool de todas formas:

- pedirla en la misma llamada cuesta un 5% mas (0,208 s -> 0,218 s por cada 80
  fotos) y no cambia ningun otro valor que se lea;
- encogerla a 16 px en WebP son **142 bytes** (200 en base64) y 0,16 ms;
- se guarda en el indice, en una columna nueva. Las bases de datos anteriores
  se migran solas al arrancar y no pierden nada.

En el listado viajan solo las de las primeras 1.500 fotos: en una carpeta de
3.000 serian 0,6 MB, y para cuando se baja tanto las miniaturas de verdad ya
estan hechas. Una foto que no traiga miniatura incrustada (escaneos, PNG, ya
editadas) consigue la suya la primera vez que se genera su miniatura normal,
asi que a la segunda visita la carpeta ya esta completa.

| Carpeta de 80 fotos de camara | Antes | Ahora |
|---|---|---|
| Listado | 0,003 s (8 KB) | 0,003 s (24 KB) |
| La rejilla deja de estar gris | al llegar las miniaturas | **0,003 s** |
| Primera pantalla ya nitida | 0,28 s | 0,26 s |

### Cuantas fotos descomprimir a la vez

El tope de decodificaciones simultaneas (lo que acota la memoria) estaba en "un
nucleo menos", con la idea de que la interfaz siguiera respondiendo. Medido en
el NAS de 4 nucleos, con 12 miniaturas de 40 MB / 8 vistas previas a la vez /
pico de memoria:

| Turnos | 12 miniaturas | 8 vistas previas | Pico |
|---|---|---|---|
| 2 | 2,27 s | 3,17 s | 214 MB |
| 3 | 1,67 s | 2,52 s | 290 MB |
| **4** (uno por nucleo) | **1,18 s** | **1,67 s** | 383 MB |
| 6 | 1,32 s | 2,08 s | 360 MB |

Dejar un nucleo libre solo era mas lento, y repartir de mas tambien. A quien
hay que apartar del camino no es a las peticiones del usuario sino al trabajo
de fondo, y de eso se encarga la espera de silencio: el pre-generado no toca
nada hasta que el usuario lleva medio segundo sin pedir. Con eso, abrir una
carpeta es MAS rapido que antes de todos estos cambios (1,18 s frente a 1,31 s)
y el pico de memoria sigue siendo 8 veces menor.

### Lo que se probo y NO se quedo

- **Una segunda base de datos.** Ya hay una (el indice SQLite, con WAL y
  `synchronous=NORMAL`) y hace su trabajo: listar 3.000 fotos son 0,05 s y el
  mapa 0,00 s. Una base de datos no puede aliviar la RAM de esta app, porque la
  RAM no se va en datos sino en PIXELES descomprimidos. Guardar ademas las
  miniaturas como blobs dentro de SQLite seria peor: servir un fichero con
  `send_file` no pasa por memoria, y leer un blob si.
- **Un servidor de produccion (waitress) en vez del de Flask.** Medido con 8
  clientes pidiendo 300 miniaturas cacheadas: 310 peticiones/s con el actual
  frente a 320 con waitress. No compensa anadir una dependencia por eso.
- **Usar la miniatura EXIF incrustada en el JPEG como miniatura de la
  galeria**, para saltarse la descompresion. Suele ser de 160x120 y la galeria
  pinta a 300 px (el doble en pantallas retina): se veria borrosa. Para una
  version de 16 px, en cambio, es perfecta: es de donde sale la diminuta.
- **Un commit por foto** al guardar las diminutas. Salia mas caro que generar
  la propia miniatura, porque el repaso del indice comparte el cerrojo de
  escritura. Se guardan de 32 en 32.
- **Bajar `optimize` al guardar en JPEG.** Parecia costar 2,5 s, pero esa
  medida estaba hecha sobre ruido sintetico. En una foto de verdad son 0,17 s y
  ahorran un 16% de tamano: compensa, se queda como estaba.

### Como Fotos del iPhone (cuarta pasada)

Medido con 60.000 fotos (*Subcarpetas* en la raiz) en un movil simulado con la
CPU 4 veces mas lenta:

| | Antes | Ahora |
|---|---|---|
| Bajar deprisa (una fila por cuadro): cuadro tipico | 50 ms (20 fps) | 16,7 ms (60 fps) |
| Bajar deprisa por una zona no vista: huecos sin miniatura | 92 % | 0-4 % |
| Bajar despacio: cuadros de mas de 33 ms (de 240) | 50 | 0 |
| Tras un tiron largo, hasta ver las miniaturas | 690 ms | 130-190 ms |
| Abrir la app por primera vez (hasta la rejilla) | 2,0 s | 0,9-1,1 s |
| Recargar la app (hasta la rejilla) | 0,95 s | 0,55-0,85 s |
| Seleccionar las 60.000 | segundos | 31 ms |

**Rejilla**

- **Tarjetas colocadas a mano.** Antes las colocaba el navegador (CSS grid
  entre dos separadores) y en cada fila nueva se quitaban y volvian a poner
  TODAS las tarjetas vivas. Ahora cada una va en posicion absoluta dentro de
  una rejilla con la altura total ya puesta: al bajar una fila se quitan las de
  una fila y se anaden las de otra, y el resto ni se entera.
- **Miniaturas por posicion, no por tarjeta.** Se traen las de pantalla y las
  de varias pantallas por delante EN EL SENTIDO del scroll, antes de que
  existan sus tarjetas: cuando el hueco entra en pantalla, la miniatura ya
  esta en memoria. Un lote cuyas fotos han quedado lejos se cancela.
- **`data:` en vez de `blob:`.** Dar cada miniatura a su imagen como blob
  costaba tres viajes a otro proceso del navegador; era lo que mas tiempo se
  llevaba del hilo principal al bajar (de 22 a 38 fps solo con este cambio).
- **Un solo juego de manejadores** en la galeria en vez de siete por tarjeta,
  tarjetas clonadas de un molde, y el nombre del archivo fuera del arbol de
  pintado hasta que se pasa el raton.
- **Color de la foto en vez de hueco gris.** Las tarjetas sin version diminuta
  (a partir de la 1.500) nacen del color dominante que el indice ya conoce.
- **Tamano de las miniaturas**: pellizcar con dos dedos (o Ctrl + rueda)
  cambia el numero de columnas, como en Fotos. Se recuerda en el dispositivo.
- En movil la rejilla va de borde a borde y la linea de tiempo se dibuja
  encima, sin quitarle ancho.
- La ventana "Preparando miniaturas" ya no tapa la galeria: queda la pastilla
  con el porcentaje (pulsandola sale el detalle).

**Visor**

- **Se abre al instante**: se pinta la miniatura, que ya esta en memoria, y
  sale de su tarjeta hasta ocupar la pantalla; la vista previa la sustituye en
  el mismo sitio cuando llega. Antes: fondo negro y circulo de espera.
- **El dedo arrastra la foto**: hay tres laminas (la abierta y sus dos
  vecinas, ya cargadas) y al soltar encaja en la siguiente. Antes el gesto
  solo se miraba al soltar.
- **Arrastrar hacia abajo** encoge la foto y la devuelve a su tarjeta.
- Un toque esconde o ensena los mandos. En movil, estrellas y acciones bajan
  a una barra inferior y arriba quedan cerrar, nombre y fecha (que ahora sale
  del listado, sin preguntar al servidor por cada foto).

**Arranque**

- El listado guardado en el dispositivo y la confirmacion del NAS se piden en
  la primera linea de la pagina, mientras el navegador lee el resto.
- La pagina se sirve ya montada y comprimida (antes se rehacia en cada
  visita), y los estilos del editor ya no frenan el primer pintado.
- La fecha de cada foto se calcula sin expresion regular y con un `Date` por
  hora distinta, no por foto.

No se ha tocado el tamano de las miniaturas (300 px): cambiarlo obligaria a
rehacer toda la cache del NAS.

### Abrir al instante (tercera pasada)

Medido con 60.000 fotos en un movil simulado (CPU 4 veces mas lenta), hasta
ver la rejilla:

| | Antes | Ahora |
|---|---|---|
| Volver a una carpeta ya vista | 1,1-5 s | 0,2 s |
| Abrir la app otro dia | 1-3,5 s | 0,6 s |
| Miniaturas pedidas al NAS al volver | todas | ninguna |
| Servidor, listado ya hecho | 300-500 ms | 20 ms (o un 304) |

- **Carpetas en memoria** (servidor): cada carpeta se lee una vez y se guarda
  con su fecha de modificacion, que cambia cuando se crea, borra o renombra
  algo dentro (toda escritura de la app pasa por un renombrado). Reabrir son
  un `stat` por carpeta, no por foto. Las que llevan mas de 10 minutos se
  releen de fondo por si otro programa reescribio una foto en el sitio.
- **Listado ya hecho** (servidor): la respuesta se guarda comprimida con una
  huella (fechas de las carpetas + contadores de cambios de las bases SQLite).
  El ETag sale del contenido: si nada visible ha cambiado, es un 304.
- **Listados en el dispositivo** (navegador): lo ultimo que se vio de cada
  carpeta se pinta al momento (memoria en la sesion, IndexedDB entre
  sesiones) y a la vez se pregunta al servidor; si algo cambio, se repinta en
  el mismo sitio.
- **Miniaturas en el dispositivo** (navegador): las que llegan se guardan en
  IndexedDB (hasta 40.000) y la siguiente vez salen de ahi sin tocar la red.
  IndexedDB y no Cache Storage porque este exige HTTPS y la app se abre por
  la IP del NAS.

### Listados, red y procesos (segunda pasada)

Medido con 6.000 fotos sinteticas (mismas cifras relativas en el NAS, que es
varias veces mas lento):

| Peticion | Antes | Ahora |
|---|---|---|
| Carpeta de 3.000 fotos | 100 ms, 401 KB | 28 ms, 32 KB (gzip) |
| Raiz con 2 carpetas | 14 ms | 2 ms |
| Subcarpetas, 6.000 fotos | 307 ms, 925 KB | 62 ms, 65 KB |
| Fotos sin GPS (6.000) | 241 ms | 34 ms |

- El listado usa `os.scandir` y cadenas en vez de objetos `Path`: el tipo de
  cada entrada viene del propio listado del directorio, sin un `stat` extra ni
  ordenar objetos `Path` (era la mitad del tiempo).
- Una carpeta normal pide al indice solo SUS fotos, no las de todo el
  subarbol (en la raiz eran todas las filas de la base).
- "Fotos sin GPS" comprueba que existen con un listado por carpeta, no un
  `stat` por foto.
- JSON y HTML viajan en gzip (nivel 1, unos ms por MB) y con ETag: si no ha
  cambiado, el navegador recibe un 304 sin cuerpo. Los estaticos grandes del
  editor (3 MB de motor y 11 MB de ONNX Runtime) se comprimen **una vez** a
  `/app/data/gz_cache` y se sirven ya comprimidos (3,2 MB -> 0,9 MB y
  11 MB -> 2,8 MB); siempre se revalidan, para no mezclar un `editor.js` nuevo
  con un motor viejo.
- SQLite con la base mapeada en memoria y 16 MB de cache.
- La orientacion de JPEG/PNG/WebP/TIFF se lee con PIL (solo la cabecera, ~1 ms)
  en vez de arrancar ExifTool (cientos de ms en el NAS) al abrir el editor o
  girar.
- En la galeria, si se cambia de carpeta mientras se pintaba otra, el pintado
  viejo se abandona en vez de seguir creando tarjetas que nadie vera.

## Filtros de fecha

Los filtros **Desde** y **Hasta** (y el orden) van por la fecha de los
METADATOS, la fecha real en que se hizo la foto, no por la del archivo. La
diferencia importa: una foto de 2005 copiada al NAS tiene fecha de archivo de
hoy, asi que filtrando por ella "Desde" parecia funcionar (todo es posterior a
cualquier fecha que pongas) mientras que "Hasta" vaciaba la galeria. La fecha la
sirve el indice junto al listado de la carpeta, sin releer nada, y solo se usa
si la foto no ha cambiado desde que se indexo; si de esa foto aun no se sabe
nada, se recurre a la del nombre (si se renombro por EXIF) y por ultimo a la
del archivo.

Los calendarios solo dejan elegir dias **dentro del intervalo de las fotos que
se estan viendo** (de la mas antigua a la mas reciente; se indica junto al
filtro, p. ej. "02/03/2024 – 20/08/2025"). Si al cambiar de carpeta
una fecha puesta queda fuera, se ajusta al extremo, y "Desde" nunca pasa de
"Hasta".

### De donde sale la fecha de una foto

No todas las fotos guardan la fecha en el mismo sitio, y mirar solo
`EXIF:DateTimeOriginal` -que es lo que se hacia- dejaba sin fecha a fotos que
SI la tienen: un JPEG exportado por un editor (Affinity Photo, Photoshop,
Lightroom) suele llevarla solo en XMP, un escaneo catalogado en IPTC, y una foto
reguardada a veces solo conserva el `DateTime` de IFD0 (que ExifTool llama
`ModifyDate`). En la app eso se veia como "Sin fecha EXIF" al lado de la fecha
del archivo, aunque Fotos del iPad ensenara la fecha buena de la misma foto; y
ademas esas fotos se quedaban fuera del orden por fecha, de los filtros y del
renombrado por EXIF.

Ahora se miran todos estos campos, y vale el primero que traiga una fecha:

| Orden | Campo | De donde viene |
|---|---|---|
| 1 | `EXIF:DateTimeOriginal` | camaras y moviles: cuando se disparo |
| 2 | `EXIF:CreateDate` | cuando se digitalizo |
| 3 | `XMP:DateTimeOriginal` | editores que copian la fecha de toma a XMP |
| 4 | `XMP:DateCreated` | Affinity, Photoshop, Lightroom |
| 5 | `XMP:CreateDate` | XMP basico |
| 6 | `IPTC:DateCreated` + `TimeCreated` | catalogacion y agencias |
| 7 | `QuickTime:CreateDate` | contenedores HEIC |
| 8 | `PNG:CreationTime` | PNG |
| 9 | `EXIF:ModifyDate` / `XMP:ModifyDate` | ultimo reguardado (lo menos fiable) |

Los campos se piden a ExifTool CON su grupo (`-G0`): sin eso, `DateCreated` a
secas puede venir de XMP o de IPTC y ExifTool devuelve uno de los dos sin decir
cual. `/api/dateinfo` responde ademas con `date_source`, que dice de que campo
salio la fecha que se ensena.

Al cambiar la fecha se escribe `-AllDates` (los tres campos EXIF) y, solo en las
fotos que YA los traen, tambien los de XMP e IPTC, con `-wm w` para que no se
cree ninguno nuevo: asi no se queda la fecha antigua en un campo que otro
programa lea antes. Un desplazamiento incluye ademas los campos de XMP -desplazar
no crea nada- y por eso ya funciona en fotos cuya fecha vive solo ahi, que antes
respondian "no tiene fecha previa que desplazar" teniendola.

Las fotos que se indexaron con la lista de campos anterior y se quedaron sin
fecha se marcan para releer la primera vez que arranca la version nueva (tabla
`meta`, clave `date_tags`): su archivo no ha cambiado, asi que el repaso normal
ni las miraria.

### Cuando la fecha no es una fecha

Un campo EXIF puede traer texto con un prefijo de codificacion delante
(`ASCII\0\0\0...`), y ahi ExifTool corta el valor en el byte nulo y devuelve
literalmente `ASCII`. Un archivo con los metadatos tocados puede devolver
cualquier otra cosa donde deberia ir la fecha. Por eso la app da por buena una
fecha solo si tiene forma de fecha; si no la tiene:

- no se guarda en el indice ni se ensena en la interfaz,
- la fila del indice se marca para releer, asi que una fila envenenada no se
  queda para siempre,
- y se vuelve a leer el archivo, que es lo que se hacia antes de que existiera
  el indice.

Lo mismo con el renombrado: un valor que no es una fecha no puede acabar en el
nombre del archivo.

## Estrellas

Cada foto se puede clasificar de 1 a 5 estrellas para marcar las buenas y
volver a encontrarlas despues.

Donde se ponen:

- **En el visor**: la fila de estrellas de la barra superior, o directamente con
  el teclado —teclas `1` a `5` para puntuar y `0` para quitar la puntuacion—,
  sin soltar las flechas de pasar fotos.
- **Sobre una seleccion**: el boton **Estrellas** de la barra de seleccion aplica la
  misma puntuacion a todas las fotos seleccionadas de una vez.

En la rejilla, las fotos puntuadas ensenan sus estrellas en la esquina inferior.

El filtro esta en **Filtros**. Pulsando una estrella se ven las fotos con **esa
puntuacion o mas** (volver a pulsarla quita el filtro); **Sin estrellas** deja
solo las que no tienen ninguna. Se conserva al cambiar de carpeta, igual que el
orden, y mientras esta puesto se ve como etiqueta bajo la barra superior. En
**Ordenar** hay ademas **Con mas estrellas primero**.

### Donde se guardan

En `XMP:Rating`, que es el campo **estandar** de 0 a 5: el mismo que leen y
escriben Lightroom, Bridge, digiKam o el Explorador de Windows. La clasificacion
viaja por tanto DENTRO del archivo, asi que sobrevive a mover la foto a otro
disco, renombrarla o borrar el indice, y las fotos que ya llegaran puntuadas
desde otro programa aparecen ya clasificadas. Quitar las estrellas borra el
campo en vez de dejar un `0` escrito.

El indice guarda una copia de la puntuacion (columna `rating`) para que filtrar
sea instantaneo: preguntarsela a ExifTool foto a foto seria un proceso por
tarjeta. La primera vez que arranca esta version, el indice marca sus fotos para
releerlas una vez y recoger las puntuaciones que ya tuvieran.

Al escribir la puntuacion se conserva **exacta** la fecha de modificacion del
archivo (`-P` y `os.utime`). No es un detalle menor: la clave de la cache de
miniaturas incluye esa fecha, y clasificar una carpeta a base de clics obligaria
a regenerar las miniaturas de unas fotos que no han cambiado de aspecto. Lo que
si cambia es el tamano del archivo, asi que una copia de seguridad que compare
tamano y fecha (rsync, Hyper Backup) sigue viendo la foto como modificada.

## Para reeditar

Al repasar fotos aparecen algunas que piden volver al RAW y pasar por el
revelado completo. Se marcan en un toque para hacerlo mas adelante:

- **En el visor**: el boton del pincel de la barra superior, o la tecla **R**.
  Volver a pulsar quita la marca. El boton se pone naranja si la foto la lleva.
- **Sobre una seleccion**: **Mas > Marcar para reeditar**. Si todas las
  seleccionadas ya estan marcadas, la misma opcion las desmarca.

En la rejilla las fotos marcadas llevan un distintivo naranja en la esquina
superior derecha. Para sacarlas, **Filtros > Para reeditar** (se combina con el filtro de estrellas y los demas). Con
**Subcarpetas** activado se ven las de todo el arbol de carpetas.

La marca se guarda **dentro de la foto**, en `XMP:Label = Reeditar`: la etiqueta
estandar de Lightroom, Bridge y digiKam. Igual que las estrellas, no toca ni un
pixel, conserva la fecha del archivo y sobrevive a copiar la foto o a borrar el
indice. Al quitarla solo se borra la etiqueta de las fotos que la llevan: una
foto con otra etiqueta de color puesta en Lightroom no la pierde.

## Filtrar por objetivo

En **Filtros**, el apartado **Objetivo** lista los objetivos con
que se hicieron las fotos que se estan viendo, con cuantas hay de cada uno. Se
pueden marcar varios y se combina con la ubicacion, las fechas y las estrellas.
Las fotos que no dicen con que objetivo se hicieron (escaneos, capturas,
objetivos manuales) salen en **Sin datos de objetivo**.

El objetivo se lee de los metadatos de la propia foto, RAW incluidos:
`EXIF:LensModel`, que escriben Canon, Nikon Z, Sony, Fuji y los moviles, o
`XMP:LensModel` / `XMP:Lens` si la foto ha pasado por Lightroom. Lo lee el
indice en su repaso normal; al actualizar a esta version, el primer repaso
relee una vez todas las fotos ya indexadas para sacar su objetivo (de fondo, sin
dejar la rejilla sin fechas mientras tanto). Algunas reflex antiguas solo
guardan el objetivo en sus MakerNotes, que el repaso no lee para no hacer lento
cada RAW: esas fotos salen como "Sin datos".

## Filtrar por color

En **Filtros**, el apartado **Color** abre doce circulos (rojo, naranja,
amarillo, verde, turquesa, azul, morado, rosa, marron, blanco, gris y negro).
Al tocar uno salen las fotos en las que ese color ocupa al menos un 10% de la
imagen; con varios marcados, las que tienen todos a la vez (azul + blanco para
cielos con nubes, verde + azul para paisajes...). Cada circulo dice cuantas
fotos de las que se ven lo tienen. Se combina con los demas filtros.

Los colores los saca el indice en su repaso normal de la miniatura que la camara
mete en la foto (la misma de la version diminuta), asi que no cuesta leer mas:
la reduce a 40 px, quita las franjas negras que suelen traer esas miniaturas y
cuenta que parte cae en cada color. Las fotos que no traen miniatura (escaneos,
PNG, algunas editadas) los toman de su miniatura de la cache, o la primera vez
que se genera. Al actualizar a esta version, el primer repaso relee una vez las
fotos ya indexadas para sacar sus colores, de fondo.

## Renombrar despues de aplicar GPS

El flujo normal es subir la foto, ponerle la ubicacion y renombrarla. Por eso,
al terminar de poner la **Ubicacion** a una seleccion la app
pregunta si se quieren **renombrar tambien** esas mismas fotos. Aceptando, se
encadena el renombrado por EXIF sobre exactamente las fotos que recibieron las
coordenadas (las que fallaron quedan fuera), sin tener que volver a
seleccionarlas. El nombre sale del lugar que se acaba de escribir, que ya esta
en la foto.

## Favoritos

La estrella junto al nombre de la carpeta marca la carpeta que se esta viendo. Los
favoritos se guardan como rutas completas dentro del NAS, asi que pulsarlos
cambia la carpeta de trabajo a esa ruta y la galeria arranca alli, vengas de
donde vengas.

## Mapa

**Mapa**, en la columna izquierda, abre en un mapa las fotos de la carpeta actual y sus
subcarpetas que tengan coordenadas, servidas por el indice (ver arriba): la
primera apertura tarda lo que tarde el indice en construirse, y a partir de ahi
es instantanea. El mapa no usa ninguna libreria externa: los mosaicos de OpenStreetMap
se colocan segun la proyeccion Mercator y los marcadores se agrupan por celdas de
pantalla, de modo que mil fotos del mismo sitio no tapan el mapa. Pulsando un
grupo se abren ESAS fotos como un album: la galeria muestra solo las de ese
punto (aunque esten en carpetas distintas) con todas las herramientas de
siempre, y las migas dicen "carpeta > Mapa > Este lugar" para volver. El album se
guarda como el recuadro de coordenadas del grupo, no como una lista de rutas,
asi que sobrevive a renombrar, editar o cambiar fechas: cambia el nombre del
archivo, pero no el sitio donde se hizo la foto. Pulsando una foto suelta se ve
su miniatura y se puede abrir en el visor; para acercarse estan los botones
+ / -, la rueda y el pellizco. Las imagenes del mapa las descarga el navegador, asi que el dispositivo
necesita internet; si no lo tiene, avisa pero las fotos siguen situadas y se
pueden abrir.

## Editor LightCraft (aspecto Lightroom)

Al pulsar **Editar** en el visor se abre un editor oscuro al estilo del modulo
Revelar de Lightroom: histograma, perfiles creativos, **Luz** (exposicion,
contraste, iluminaciones, sombras, blancos, negros y curva), **Color**
(balance de blancos, intensidad, saturacion, mezcla de color por bandas, mezcla
de blanco y negro, gradacion de color), **Efectos** (textura, claridad,
neblina, viñeta, granulado), **Detalle** (enfoque y reduccion de ruido),
**Optica**, **Geometria** y **Calibracion**, mas **Recortar y enderezar**
(proporciones, angulo, girar y voltear), **Auto**, antes/despues (`\`),
deshacer/rehacer y zoom 1:1.

**Curva de tonos** (en Luz): curva por puntos en los canales Maestro,
Rojo, Verde y Azul, con el histograma del canal de fondo, como en Lightroom.
Clic sobre la curva añade un punto; arrastrarlo lo mueve; sacarlo del recuadro
o doble clic lo quita; doble clic en el fondo deja el canal recto. Se dibuja
con la misma interpolacion (Hermite monotona) que aplica el motor. Debajo
sigue la curva parametrica (iluminaciones, claros, oscuros, sombras).

**Fuerza de los controles**: los RAW (CR3 incluido) se editan a partir de su
vista previa JPEG incrustada, asi que todo trabaja sobre imagenes ya
reveladas, y LightCraft calibra varios controles para luz RAW lineal. Medidos
sobre JPEG frente a Lightroom se quedaban cortos y se han recalibrado: Sombras
(+100 levantaba la zona de sombras 7-15 niveles; ahora ~30-55, con una curva
suave sobre las sombras porque forzar el control del motor creaba halos),
Iluminaciones y Claridad (x1,5), y Contraste (ahora una curva en S que pivota
en el tono medio de cada foto: antes, en una foto oscura, +100 oscurecia
tambien los medios). Los ajustes de las mascaras, igual.

**Blancos y Negros**: los del motor estan pensados para RAW y con un JPEG
apenas movian los extremos (Negros +-100 = dos niveles). Aqui actuan como en
Lightroom con JPEG: Blancos lleva las luces altas de cada foto (hasta su
blanco real, tambien en una foto subexpuesta) hasta quemar o apagar el
blanco y Negros hunde o levanta las sombras profundas. Se aplican antes de la
curva maestra.

**Mascaras** (herramienta Mascaras, tecla `M`): capas con ajustes locales
(cantidad, temperatura, matiz, exposicion, contraste, iluminaciones, sombras,
blancos, negros, textura, claridad, neblina, tono, saturacion, enfoque,
ruido). Cada capa suma o resta componentes: pincel (pintar y borrar, tamaño,
desvanecer, flujo), degradado lineal y radial (con tiradores sobre la foto, o
trazandolos arrastrando), rango de color (tocar la foto), rango de luminancia,
y **cielo, sujeto y fondo con IA**.

**Sujeto, Cielo y Fondo** usan dos modelos de segmentacion pequeños que corren
en el navegador con ONNX Runtime Web (nunca en el NAS): U^2-Net ligero para el
motivo principal (personas, animales, objetos) y U^2-Net entrenado para cielos
(convertido de ncnn a ONNX con `tools/ncnn2onnx.py`). El resultado se le da a
LightCraft como mascara de segmentacion y vale para la vista previa y para la
foto guardada. Los bordes se ajustan a los de la foto ("Ajustar bordes"). Se
descargan (20 MB) solo la primera vez que se usan; luego quedan en la cache
del navegador. Licencias en `static/lightcraft/ai/NOTICE.md`. Limitacion
conocida: los cielos nocturnos estrellados no los detecta.

**Corregir** (tecla `H`): pincel corrector de imperfecciones de LightCraft.
Se pinta sobre la mancha y se rellena a partir de otra zona: *Eliminar* busca
solo el origen que mejor encaja con el entorno y funde el tono, *Reparar* hace
lo mismo con el origen que se elija, *Clonar* copia tal cual. Tamaño,
desvanecer y opacidad; el origen se ve como contorno discontinuo y se puede
arrastrar o pedir otro ("Buscar otro origen").
La superposicion roja muestra la seleccion; al mover un ajuste se oculta
para ver el efecto. Capas visibles u ocultas, invertir, renombrar, borrar.

**iPhone**: con pantalla estrecha el editor cambia a la disposicion de
Lightroom movil: foto grande, una barra de herramientas abajo (Auto, Perfil,
Luz, Color, Efectos, Detalle, Optica, Geometria, Mascaras, Recortar) y un
panel corto solo con el grupo elegido. Los deslizadores se arrastran desde
cualquier punto de la fila (no hay que atinar con el tirador); arrastrar en
vertical desplaza el panel; doble toque devuelve el valor por defecto.
Mantener pulsada la foto enseña el antes.

**Zoom con los dedos** (como Fotos en iPhone/iPad): pellizcar amplia o
reduce alrededor de los dedos (hasta 8x); uno o dos dedos desplazan la foto,
con inercia al soltar y bordes elasticos que rebotan; doble toque acerca en
ese punto y otro doble toque vuelve a encajar. Al terminar el gesto se revela
a la resolucion que se ve, para que el detalle no salga pixelado. En
Mascaras, dos dedos hacen zoom y desplazan sin pintar (un trazo empezado se
anula), y un dedo sigue pintando o moviendo tiradores. En el ordenador: clic
para acercar/encajar, arrastrar para moverse, pellizco del trackpad o
Ctrl+rueda para el zoom y rueda para desplazarse. Si el telefono
no tiene memoria para revelar la foto entera al guardar, se ofrece guardarla
a 4096 px (o 2560).

**El visor tiene el mismo zoom**: pellizco hasta 8x, desplazar con uno o dos
dedos con inercia, doble toque para acercar o encajar y, en el ordenador,
clic, arrastre, Ctrl+rueda o pellizco del trackpad. Al ampliar, la vista
previa (2048 px) se cambia por el original si el navegador lo sabe abrir
(JPEG, PNG, WebP), para ver el detalle real. Sin zoom, deslizar sigue
cambiando de foto y deslizar hacia abajo cierra.

**Auto**: no es el de LightCraft. Aquel aplica una receta fija pensada para
RAW (Contraste +68, Iluminaciones -66, Sombras +52) y con JPEG, que ya vienen
revelados, comprimia el rango y oscurecia: fotos grises y sin visibilidad.
El de Geotagger mide: revela la foto en pequeño, mira su histograma y ajusta
hasta llegar a unos objetivos. Exposicion para el tono medio (sin contar un
fondo negro o un cielo quemado, y conservando algo del caracter de la foto),
Iluminaciones si hay zonas quemadas, Sombras si hay zonas grandes empastadas
y, por ultimo, niveles en la curva maestra: el 0,5 % mas oscuro a negro, el
0,5 % mas claro a blanco y un punto central para el tono medio. Esos puntos
quedan a la vista en la curva y se pueden retocar.

El motor es el de [LightCraft](https://github.com/storytold/lightcraft)
(reimplementacion libre de Lightroom en Rust, MIT/Apache-2.0): su pipeline de
revelado en coma flotante de 32 bits, compilado a WebAssembly
(`static/lightcraft/`, fuente del puente en `lightcraft-bridge/`). **Corre en
el navegador**, en un Worker:

- Mientras se edita trabaja sobre una **copia de trabajo de 2048 px** que
  prepara el NAS (`/api/edit_proxy`: JPEG calidad 95 sin submuestreo de
  color, con el perfil de color; se decodifica con la escala del propio JPEG
  y queda en cache). Antes el movil bajaba el original entero (20-40 MB) y lo
  descomprimia solo para trabajar a 2048 px. Medido con 24 Mpx: 2,7 MB en vez
  de 18 MB, y el motor la abre en 0,16 s en vez de 0,77 s.
- **El acabado de cada fotograma lo pone la GPU** (WebGL2, `gl.js`). El motor
  prepara una vez lo que depende de los pixeles vecinos (imagen con el balance
  de blancos, base, claridad, textura, neblina, mascaras) y lo sube como
  texturas; al mover un control solo recalcula unos parametros (1-3 ms) y el
  sombreador hace el resto a la resolucion completa de la pantalla. Antes lo
  hacia la CPU entero en cada paso (80-130 ms) y por eso habia que arrastrar a
  media resolucion. El sombreador es la traduccion del de LightCraft
  (`finish.wgsl`) y usa sus mismos parametros: comparado con el motor en una
  treintena de casos, la diferencia maxima es de 1 nivel sobre 255. Ruido,
  optica, geometria y pinceladas rehacen la imagen, asi que arrastrando se ven
  a menor tamano y nitidos al soltar. Sin WebGL2, revela la CPU como antes.
- **Abrir es inmediato**: se enseña la foto que el visor ya tenia y el motor
  (precargado con el visor) empieza con esa misma vista previa; cuando llega la
  copia de trabajo del NAS, la sustituye sola.
- **Guardar tambien**: el editor se cierra en el acto y el visor y la galeria
  enseñan la edicion como se veia mientras se revela de verdad. Si el guardado
  falla se avisa, y al volver a editar esa foto los ajustes siguen ahi (hasta
  recargar la pagina).
- **Al guardar, revela el NAS** (`/api/edit_develop`), con el mismo motor
  compilado para su procesador (`lc-export`, ver
  `lightcraft-bridge/src/bin/lc_export.rs`; misma salida que el navegador:
  0,002 niveles de diferencia media). El movil solo manda los ajustes y las
  mascaras de la IA, el editor se cierra al momento y un aviso dice
  "Guardando la edicion..." hasta que la galeria se actualiza. Revelar 24 Mpx
  en coma flotante pide ~1,5 GB: en el movil eso tumbaba el editor. El NAS lo
  hace de una en una y solo si tiene memoria libre.
- Si el NAS no tiene `lc-export` o le falta memoria, se hace como antes: el
  navegador descarga el original, lo revela y sube el JPEG terminado
  (`/api/edit_upload`). Las dos vias le ponen los metadatos del original
  (GPS, fechas, estrellas...) y la orientacion a 1.
- Originales PNG/WebP/TIFF/HEIC: el resultado llega en PNG sin perdida y se
  guarda en su formato. RAW: se revela su vista previa incrustada y se crea un
  `_edit.jpg` al lado, como antes.
- Girar o voltear sin tocar nada mas sigue siendo la via **sin perdida**
  (solo cambia la etiqueta Orientation).
- Si el navegador no puede con WebAssembly, se abre el editor clasico.

**Por que no una version mas nueva de LightCraft**: se probo la 0.23.0
(diciembre de 2026). Compila y pasa las pruebas, pero en el navegador es mas
lenta (Sombras pasa de ~115 a ~780 ms por fotograma en CPU; el resto, un
20-60 % mas), y su version web tampoco usa la GPU. Si se actualiza, hay que
revisar `lightcraft-bridge/src/gpu.rs` y el sombreador de `gl.js`, que siguen
los parametros internos de esta revision.

Para actualizar el motor: cambiar `rev` en `lightcraft-bridge/Cargo.toml` y
ejecutar `lightcraft-bridge/build.sh` (necesita Rust con el target
`wasm32-unknown-unknown` y `wasm-bindgen-cli` 0.2.129). El `Dockerfile`
compila ademas `lc-export` para el NAS en una etapa aparte (unos minutos la
primera vez; Docker la reutiliza mientras no cambie `lightcraft-bridge/`). Si
esa compilacion fallara, la imagen se crea igual y se revela en el navegador.

### Fidelidad: dos fallos que lo hacian menos fino que LightCraft

- **El editor trabajaba sobre la vista previa del visor** (WebP calidad 88 a
  2048 px). Con sombras, curvas o claridad fuertes, los artefactos del WebP se
  amplificaban en bandas y bloques. Ahora el motor decodifica el **original**
  (JPEG/PNG/WebP/TIFF) o la vista previa grande incrustada en el RAW, con sus
  propios codecs y perfil de color; la vista previa del servidor solo se usa
  para HEIC. Al guardar se reutiliza el original ya descargado. La del RAW se
  extrae una vez y se cachea.
- **Contraste, blancos y sombras cambiaban la saturacion.** Se aplican como
  curva de tonos y el motor, por defecto, re-satura despues de toda curva
  (`refine_saturation`), lo que con contraste +100 subia la saturacion un 27 %.
  Lightroom no lo hace: ahora solo se activa si el usuario dibuja una curva.

## Edicion de fotos

Desde el visor (boton de ajustes en la cabecera) se pueden girar, recortar y
ajustar luz y color las fotos:

- **Girar y voltear** es SIN PERDIDA: solo se reescribe el tag EXIF
  `Orientation`, los pixeles no se tocan. Funciona incluso en RAW. Si la unica
  edicion es un giro, se guarda por esta via automaticamente.
- **Recortar y ajustar** obligan a recodificar los pixeles: se sobrescribe el
  original a calidad 95, avisando antes. Los metadatos (GPS, fechas, camara) se
  copian con ExifTool al archivo resultante.
- **Herramientas de restauracion** (pensadas para fotos antiguas):
  - *Equilibrar color*: estira cada canal RGB con su propio rango. Quita de
    golpe la dominante amarillenta del papel viejo y devuelve el contraste, algo
    que un estirado comun no puede hacer (aplasta el canal que vive en la franja
    mas baja).
  - *Punto negro* y *punto blanco*: niveles manuales para una foto desvaida.
  - *Sombras* y *luces*: recuperan detalle en las zonas oscuras o quemadas.
  - *Temperatura* y *tinte*: afinan a mano la dominante (ambar-azul y
    verde-magenta).
  - *Auto restaurar*: calcula el equilibrio por canal y el relleno de sombras, y
    lo deja puesto en los controles para poder retocarlo. Tambien se puede
    aplicar a VARIAS fotos a la vez seleccionandolas y con **Mas > Restaurar color automaticamente**:
    cada foto se analiza por separado.
  - *Enderezar*: rota +-15 grados y recorta al mayor rectangulo centrado con la
    misma proporcion, de modo que no quedan esquinas vacias. El factor depende
    solo de la proporcion y del angulo, asi que el editor calcula exactamente el
    mismo encuadre que el servidor.
  - *Nitidez*: una sola mascara de enfoque cubre las dos direcciones. Hacia la
    derecha realza el detalle (escaneados, fotos blandas); hacia la izquierda
    suaviza el grano. El radio del desenfoque va con la resolucion, asi que la
    vista previa muestra el mismo efecto relativo que el archivo final.
- **Los RAW no se pueden sobrescribir**: al recortar o ajustar uno se guarda un
  JPEG nuevo junto al original (`nombre_edit.jpg`) y el RAW se queda intacto.

### Coste de guardar

Escribir metadatos con ExifTool obliga a reescribir el archivo entero, y en PNG
sale caro: casi 3 s en uno de 23 MB (unas 3 veces mas por MB que en JPEG),
mientras que LEERLOS cuesta centesimas. Por eso al guardar:

- El bloque EXIF del original (fechas, GPS, camara) se incrusta al escribir el
  archivo, con Orientation puesto a 1 porque el giro ya va en los pixeles.
- Solo se pasa por ExifTool cuando de verdad hace falta: si el original lleva
  XMP o IPTC, que no caben en el EXIF, o si no se pudo leer su EXIF (un RAW).
  Un PNG sin metadatos no necesita ninguna pasada.
- En PNG no se usa `optimize`: prueba varias estrategias para ahorrar un 2% de
  tamano y con archivos grandes no compensa.
- La miniatura y la vista previa del archivo editado se dejan hechas en la
  cache, porque el navegador las pide justo despues y regenerarlas obliga a
  decodificar otra vez la foto entera.

Con un PNG de 23 MB, un recorte pasa de 3,9 s a 1,6 s, y la vista previa
posterior de 0,22 s a 0,01 s.

La vista previa del navegador y el resultado guardado usan la misma cadena, en
el mismo orden (giro y volteo -> enderezado -> recorte -> nitidez -> equilibrio
por canal -> niveles -> temperatura y tinte -> sombras y luces -> exposicion ->
contraste -> saturacion). Los ajustes tonales se calculan con un LUT por canal
en ambos lados, y el desenfoque de la nitidez replica ImageFilter.BoxBlur de
Pillow (bordes repetidos, redondeo hacia arriba y cuantizacion entre pasadas),
comprobado bit a bit contra su salida. Lo que se ve es lo que se guarda; la
unica diferencia son unas pocas unidades en bordes muy marcados, porque la
vista previa parte de una version recomprimida de la foto.

El boton Auto no aplica nada por su cuenta: deja los valores en los controles.

La nitidez se aplica ANTES de los ajustes tonales. Ademas de ser el orden
habitual (enfocar el escaneado y graduarlo despues), permite al editor guardar
su resultado: mover exposicion, contraste o color no repite el desenfoque, y
los controles siguen respondiendo igual de rapido con la nitidez activada.
Mientras se arrastra un control que si obliga a recalcular (enderezar o la
propia nitidez) la vista previa baja de resolucion, y al soltar se vuelve a la
resolucion completa.

## Interfaz

Cada cosa esta en un solo sitio:

- **Columna izquierda**: donde se esta (mapa, favoritos, carpetas) y Ajustes. En
  movil se abre con el boton de menu.
- **Barra superior**: la carpeta actual y lo que se puede hacer con ella
  (Subcarpetas, Filtros, Seleccionar, Anadir).
- **Filtros**: todos en un panel, incluido el orden. Los que esten puestos se ven
  como etiquetas bajo la barra y se quitan desde ahi.
- **Barra de seleccion**: aparece al marcar fotos, con las mismas acciones en
  escritorio y en movil. `Ctrl+A` marca todas y `Esc` termina.
- **Avisos, menus y confirmaciones**: `toast()`, `popMenu()` y `askConfirm()`, uno
  de cada para toda la app. `Esc` cierra solo lo que este encima.

### Aspecto claro y oscuro

En **Ajustes** se elige Automatico (sigue al sistema), Claro u Oscuro; cada
navegador recuerda el suyo. Sustituye a los temas clasico y Tron: quien tuviera
Tron pasa al oscuro. Los colores son variables CSS en `:root` y
`html[data-theme="dark"]`; cambiar de tema solo cambia ese atributo, sin volver
a pintar la galeria desde JS. No se descargan fuentes: se usa la del sistema.

Para no perder fluidez en carpetas grandes, las tarjetas no llevan sombras,
filtros ni animaciones de entrada, y no hay selectores universales sueltos (un
`::selection` subia un 50 % el recalculo de estilos con 1.500 fotos). La lista
ordenada se guarda, asi que poner o quitar un filtro no vuelve a ordenar.

## Seguridad

- Los nombres de fotos y carpetas, los errores y los resultados de búsqueda de
  lugares se escapan antes de pintarlos. Antes, una foto llamada
  `<img src=x onerror=...>.jpg` ejecutaba código en el navegador.
- Las peticiones que modifican algo (subir, borrar, mover, escribir GPS...) se
  rechazan si llegan desde otra web (cabecera `Origin` distinta). Sin esta
  comprobación, cualquier página abierta en el mismo navegador podía subir
  fotos al NAS con un formulario.

## Otras variables de entorno

| Variable | Para qué sirve |
|---|---|
| `SMTP_USER` / `SMTP_PASS` | Cuenta desde la que se envían los reportes por email (el destinatario se configura en Ajustes). |
| `ALLOWED_ORIGINS` | Solo con un proxy inverso que cambie el `Host`: hosts (`host:puerto`, separados por comas) desde los que se aceptan peticiones que modifican fotos. |

## Construir y arrancar

El repositorio incluye `Dockerfile` y `docker-compose.yml` listos para el NAS:

```sh
docker compose up -d --build
```

O a mano, si prefieres no usar compose:

```sh
docker build -t geotagger .
docker run -d --name geotagger --restart unless-stopped \
  -p 5000:5000 \
  -v /share:/share \
  -v geotagger_geotagger_settings:/app/data \
  -e NAS_ROOT=/share \
  geotagger
```

Los volumenes no se pueden cambiar en un contenedor ya creado: para anadir o
cambiar un montaje hay que recrearlo (`docker rm -f geotagger` y volver a
lanzarlo). Los datos y las fotos viven en el NAS, no en el contenedor, asi que
recrearlo no pierde nada — pero conviene mantener el mismo montaje de
`/app/data` para conservar los ajustes y la cache de miniaturas.

## Requisitos

- `exiftool` instalado en la imagen (lo instala el `Dockerfile`).
- Dependencias de Python en `requirements.txt`.
- El montaje del NAS debe permitir escritura: si es de solo lectura, la
  galeria se ve pero fallan GPS, fecha y renombrado.
