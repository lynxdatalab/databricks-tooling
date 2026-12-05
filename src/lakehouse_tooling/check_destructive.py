#!/usr/bin/env python3
"""Detecta cambios que destruyen datos, comparando contra otra revisión de git.

Los cambios destructivos de Lakeflow/DLT son cuatro, y **el más frecuente no dispara ninguna
alarma**:

  1. Quitar una tabla del pipeline (``enabled: false`` o borrar la entrada).
     → La tabla queda INACTIVA: consultable, sin actualizarse, y nadie la borra nunca.
     → El CLI NO pregunta nada. El recurso `pipeline` no cambió, así que `bundle deploy` calla.
     → Esta herramienta existe principalmente por este caso.

  2. Cambiar `catalog`, `schema`, `target`, `storage` o `serverless` de un pipeline.
     → Fuerza RECREACIÓN: se borra el pipeline y con él sus materialized views y streaming tables.
     → El CLI sí pide confirmación (desde 0.228.0), pero en CI no hay terminal que responda.

  3. Que un recurso desaparezca: renombrar su clave, borrar su .yml, o sacarlo de un target.
     → Un pipeline: delete + create, mismo efecto que el 2.
     → Un dashboard, un volumen, un esquema o cualquier otro tipo salvo los jobs: el deploy lo
       borra, y `bundle deploy` pide aprobación — el deploy automático del merge falla.
     → Se lee el bundle como lo lee el CLI: `databricks.yml` y su `include`, con el `resources:`
       de primer nivel y el de cada `targets.<t>.resources`, y se compara target por target.


  4. Marcar una tabla como retirada, en los repos que llevan contrato.
     → Se DESTRUYE al vencer el periodo de gracia. Es deliberado, y por eso se separa del caso 1:
       una tabla retirada a propósito y una que se quedó colgada merecen respuestas distintas.

Compara **declaraciones**, no el estado del workspace: lee los archivos en HEAD y en la revisión
base con `git show`. No necesita credenciales, corre en segundos y es determinista — dos personas
que miren el mismo commit ven exactamente lo mismo.

Modos:
  --mode pr      Para el CI de un PR. Falla si hay hallazgos, salvo que el PR lleve la etiqueta
                 correspondiente. Es la compuerta.
  --mode report  Para el job `analizar` del deploy. Nunca falla; publica el resumen y expone
                 `destructive`/`orphaned` como outputs para que los jobs de deploy se etiqueten.

Uso:
    check-destructive --base origin/main --mode pr --labels "acepta-destruccion"
    check-destructive --base HEAD~1 --mode report --output-file "$GITHUB_OUTPUT"
"""

from __future__ import annotations

import argparse
import copy
import json
import posixpath
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from lakehouse_tooling.proyecto import ErrorDeProyecto, cargar_proveedor, resolver_raiz

#: Campos de un pipeline que, al cambiar, obligan a Databricks a RECREARLO — lo que borra sus
#: materialized views y streaming tables. No es una lista arbitraria: son los que definen dónde y
#: cómo publica el pipeline, y no se pueden alterar en sitio.
CAMPOS_QUE_RECREAN = ("catalog", "schema", "target", "storage", "serverless")

#: Etiqueta que autoriza cada familia de hallazgos. Ponerlas deja constancia de que fue una
#: decisión.
ETIQUETA_HUERFANAS = "acepta-tablas-inactivas"
ETIQUETA_DESTRUCCION = "acepta-destruccion"


@dataclass
class Hallazgo:
    severidad: str  # DESTRUCTIVO | HUERFANA | AVISO
    titulo: str
    detalle: str
    remedio: str = ""


@dataclass
class Reporte:
    hallazgos: list[Hallazgo] = field(default_factory=list)

    def add(self, *args, **kwargs) -> None:
        self.hallazgos.append(Hallazgo(*args, **kwargs))

    def por_severidad(self, severidad: str) -> list[Hallazgo]:
        return [h for h in self.hallazgos if h.severidad == severidad]

    @property
    def destructivo(self) -> bool:
        return bool(self.por_severidad("DESTRUCTIVO"))

    @property
    def huerfanas(self) -> bool:
        return bool(self.por_severidad("HUERFANA"))


# --------------------------------------------------------------------------------------------
# Lectura de la revisión base
# --------------------------------------------------------------------------------------------


def _git(raiz: Path, *args: str) -> tuple[int, str]:
    proc = subprocess.run(["git", *args], capture_output=True, text=True, cwd=raiz, check=False)
    return proc.returncode, proc.stdout


def _leer_en_base(raiz: Path, base: str, ruta: str) -> str | None:
    """Contenido de un archivo en la revisión base. None si allá no existía."""
    codigo, salida = _git(raiz, "show", f"{base}:{ruta}")
    return salida if codigo == 0 else None


def _verificar_base(raiz: Path, base: str) -> str | None:
    """Devuelve un mensaje de error si la revisión base no es alcanzable.

    Falla explícito en vez de tratar "no pude ver el antes" como "no cambió nada": ese silencio
    sería exactamente el fallo que esta herramienta existe para evitar. La causa habitual es un
    checkout con `fetch-depth: 1`.
    """
    if _git(raiz, "rev-parse", "--verify", f"{base}^{{commit}}")[0] != 0:
        return (
            f"No se pudo resolver la revisión base '{base}'.\n"
            "Causa habitual: el checkout no trajo historia. "
            "Usa actions/checkout con fetch-depth: 0."
        )
    return None


# --------------------------------------------------------------------------------------------
# A. Recursos del bundle
#
# Se leen como los lee el CLI: `databricks.yml` más los archivos de su `include`, con el
# `resources:` de primer nivel y el de cada `targets.<t>.resources`, y se comparan POR TARGET.
# Hasta el 04/12/2026 sólo se leía el primer nivel de `resources/*.yml` y sólo pipelines y jobs:
# un dashboard declarado en `targets.dev` se quitó por PR, el CI pasó en verde y el deploy de dev
# falló con «the deployment requires destructive actions».
# --------------------------------------------------------------------------------------------

#: La raíz del bundle, en el orden en que la busca el CLI (1.11 lee las cuatro).
ARCHIVOS_RAIZ = ("databricks.yml", "databricks.yaml", "bundle.yml", "bundle.yaml")

#: Lo que se lee cuando una revisión NO tiene raíz de bundle (repos de prueba, proyectos a medio
#: armar). Con raíz y sin `include`, el CLI no lee nada más, y aquí tampoco.
INCLUDE_POR_DEFECTO = ("resources/*.yml", "resources/*.yaml")

#: Nombre del único despliegue de un bundle que no declara targets. No se imprime.
SIN_TARGETS = ""

#: Tipos cuyo borrado sólo avisa: no guardan datos y se recrean volviendo a desplegar. Cualquier
#: otro tipo —también uno que esta herramienta no conozca— es DESTRUCTIVO: ante la duda, el lado
#: visible. Un falso positivo cuesta una etiqueta; un falso negativo, un deploy roto o datos.
TIPOS_SIN_DATOS = frozenset({"jobs"})

#: Cómo se nombra cada tipo en el reporte. Un tipo que no esté aquí se nombra por su clave.
NOMBRE_DEL_TIPO = {
    "pipelines": "pipeline",
    "jobs": "job",
    "dashboards": "dashboard",
    "volumes": "volumen",
    "schemas": "esquema",
    "registered_models": "modelo registrado",
    "apps": "app",
    "experiments": "experimento",
    "models": "modelo",
    "model_serving_endpoints": "endpoint de serving",
    "quality_monitors": "monitor de calidad",
    "clusters": "cluster",
    "sql_warehouses": "SQL warehouse",
    "secret_scopes": "secret scope",
    "alerts": "alerta",
}

#: Qué se pierde al borrar los tipos que guardan algo. Los demás llevan el texto genérico.
CONSECUENCIA_DE_BORRAR = {
    "pipelines": (
        "Al borrarse un pipeline se borran TODAS sus materialized views y streaming tables."
    ),
    "dashboards": (
        "El deploy borra el dashboard del workspace. `bundle deploy` lo trata como acción "
        "destructiva: el deploy automático del merge falla con «the deployment requires "
        "destructive actions», y todos los merges siguientes fallan igual hasta que se autorice."
    ),
    "volumes": "El deploy borra el volumen. Si es managed, con él se borran sus archivos.",
    "schemas": "El deploy borra el esquema, y con él lo que contiene.",
}

#: Campos que, al cambiar, obligan a recrear el recurso. Los de volúmenes y esquemas salen de la
#: configuración de ciclo de vida que trae el CLI 1.11 (motor `direct`): ahí el `name` de un
#: volumen se renombra en sitio, y el de un esquema no.
CAMPOS_QUE_RECREAN_POR_TIPO = {
    "pipelines": CAMPOS_QUE_RECREAN,
    "volumes": ("catalog_name", "schema_name", "volume_type", "storage_location"),
    "schemas": ("catalog_name", "name", "storage_root"),
}

#: Una referencia `${a.b.c}` con la gramática de nombres del CLI (admite `-` y `_` intermedios).
_SEGMENTO = r"[a-zA-Z]+(?:[-_]*[a-zA-Z0-9]+)*"
_REFERENCIA = re.compile(r"\$\{(" + _SEGMENTO + r"(?:\." + _SEGMENTO + r")*)\}")

#: Largo a partir del cual se deja de resolver un valor (ver `_resolver`).
_TOPE_DE_TEXTO = 10_000


@dataclass
class _Despliegue:
    """Lo que un target despliega: sus recursos ya combinados y sus variables resueltas."""

    recursos: dict[str, dict[str, dict]]  # {tipo: {clave: definición}}
    variables: dict[str, object]
    bundle: dict


def _cargar_yaml(texto: str | None, ruta: str, base: str | None) -> dict:
    """El YAML de un archivo del bundle. Uno roto es un error, no un archivo vacío.

    Hasta el 04/12/2026 un YAML roto se leía como `{}`: si estaba roto en la base, todo lo que
    declaraba «no existía antes», y quitarlo salía en verde.
    """
    if not texto:
        return {}
    donde = f"en la revisión base ({base})" if base else "en el cambio"
    try:
        datos = yaml.safe_load(texto)
    except yaml.YAMLError as exc:
        raise ErrorDeProyecto(f"{ruta} no es YAML válido {donde}: {exc}") from exc
    if datos is None:
        return {}
    if not isinstance(datos, dict):
        raise ErrorDeProyecto(f"{ruta} {donde} no es un mapeo de YAML.")
    return datos


def _leer(raiz: Path, base: str | None, ruta: str) -> str | None:
    """Un archivo en el árbol de trabajo (base=None) o en la revisión base."""
    if base is None:
        archivo = raiz / ruta
        return archivo.read_text(encoding="utf-8") if archivo.is_file() else None
    return _leer_en_base(raiz, base, ruta)


def _archivos(raiz: Path, base: str | None) -> list[str]:
    """Rutas relativas de los archivos del repo, en el árbol de trabajo o en la revisión base."""
    # `-z`: sin él, git entrecomilla y escapa las rutas no ASCII (`core.quotePath`) y
    # `resources/tablero_práctica.yml` no casaba con ningún patrón.
    if base is None:
        _, salida = _git(raiz, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
    else:
        _, salida = _git(raiz, "ls-tree", "-r", "-z", "--name-only", base)
    return [ruta for ruta in salida.split("\0") if ruta]


def _patron_a_regex(patron: str) -> re.Pattern[str]:
    """Un glob de `include` como regex, con la semántica del CLI.

    `*` no cruza carpetas, y `**` tampoco: el CLI (1.11) usa el glob de Go, donde `**` vale lo
    mismo que `*` (con `resources/**/*.yml` leyó `resources/sub/b.yml`, no `resources/a.yml` ni
    `resources/sub/deep/c.yml`). La ruta se limpia antes, como la limpia el CLI (`./`, `/./`, `//`
    y `..`). Las clases (`[a-z]`, `[^b]`) y el escape `\\` siguen la gramática de `filepath.Match`
    de Go, y un patrón que Go rechaza (`[a`, `[]a]`, `[a-]`, `\\` final) sale con código 2, como
    el CLI sale con «syntax error in pattern». No es `fnmatch`, cuyo `*` también casa con `/`.
    """
    original = patron
    patron = posixpath.normpath(patron)

    def invalido() -> ErrorDeProyecto:
        return ErrorDeProyecto(f"El patrón de `include` `{original}` no es un glob válido.")

    def caracter_escapado(k: int) -> tuple[str, int]:
        """Un carácter de una clase, con su escape. Como `getEsc` de Go."""
        if k >= len(patron) or patron[k] in "-]":
            raise invalido()
        if patron[k] == "\\":
            k += 1
            if k >= len(patron):
                raise invalido()
        return patron[k], k + 1

    partes, i = [], 0
    while i < len(patron):
        caracter = patron[i]
        if caracter == "*":
            partes.append("[^/]*")
            i += 1
        elif caracter == "?":
            partes.append("[^/]")
            i += 1
        elif caracter == "\\":
            if i + 1 >= len(patron):
                raise invalido()
            partes.append(re.escape(patron[i + 1]))
            i += 2
        elif caracter == "[":
            i += 1
            negada = i < len(patron) and patron[i] == "^"
            if negada:
                i += 1
            rangos: list[str] = []
            leidos = 0
            while True:
                if i < len(patron) and patron[i] == "]" and leidos:
                    i += 1
                    break
                bajo, i = caracter_escapado(i)
                alto = bajo
                if i < len(patron) and patron[i] == "-":
                    alto, i = caracter_escapado(i + 1)
                leidos += 1
                if bajo > alto:
                    continue  # Go acepta un rango invertido (`[z-a]`), que no casa con nada.
                rangos.append(
                    re.escape(bajo) if alto == bajo else f"{re.escape(bajo)}-{re.escape(alto)}"
                )
            cuerpo = "".join(rangos)
            # El glob de Go compara carpeta por carpeta: una clase nunca casa con `/`.
            if not cuerpo:
                partes.append("[^/]" if negada else "(?!)")
            else:
                partes.append(f"(?!/)[^{cuerpo}]" if negada else f"(?!/)[{cuerpo}]")
        else:
            partes.append(re.escape(caracter))
            i += 1
    return re.compile(re.sub(r"(?:\[\^/\]\*)+", "[^/]*", "".join(partes)) + r"\Z")


def _fusionar(destino: dict, origen: dict) -> None:
    """Combina `origen` sobre `destino`, recursivo en los dicts: así se aplica un override."""
    for clave, valor in origen.items():
        if isinstance(valor, dict) and isinstance(destino.get(clave), dict):
            _fusionar(destino[clave], valor)
        else:
            destino[clave] = copy.deepcopy(valor)


def _raices(raiz: Path, base: str | None) -> list[str]:
    """Las raíces de bundle que hay en una revisión. Con más de una, el CLI falla con «multiple
    bundle root configuration files found»: en el cambio es un error; en la base, no se sabe con
    cuál se desplegó la última vez, y se compara contra cada una (`revisar_recursos`)."""
    raices = [c for c in ARCHIVOS_RAIZ if _leer(raiz, base, c) is not None]
    if base is None and len(raices) > 1:
        raise ErrorDeProyecto(f"Hay dos raíces de bundle en el cambio: {' y '.join(raices)}.")
    return raices


def _despliegues(
    raiz: Path, base: str | None, archivo_raiz: str | None = None
) -> dict[str, _Despliegue]:
    """{target: lo que despliega} según el bundle de una revisión, leído desde `archivo_raiz`
    (o desde ninguna raíz, si la revisión no tiene)."""
    principal: dict = {}
    if archivo_raiz is not None:
        principal = _cargar_yaml(_leer(raiz, base, archivo_raiz), archivo_raiz, base)
    if archivo_raiz is None:
        patrones = INCLUDE_POR_DEFECTO
    else:
        patrones = principal.get("include") or []
    regexes = [_patron_a_regex(str(p)) for p in patrones]
    incluidos = sorted(
        ruta
        for ruta in _archivos(raiz, base)
        if ruta not in ARCHIVOS_RAIZ and any(rx.match(ruta) for rx in regexes)
    )
    documentos = [principal, *(_cargar_yaml(_leer(raiz, base, r), r, base) for r in incluidos)]

    comunes: dict = {}
    defaults: dict[str, object] = {}
    por_target: dict[str, dict] = {}
    variables_por_target: dict[str, dict] = {}
    bundle_comun: dict = {}
    bundle_por_target: dict[str, dict] = {}
    for ruta, doc in zip([archivo_raiz or "", *incluidos], documentos, strict=True):
        _fusionar(comunes, _mapeo(doc.get("resources")))
        _fusionar(bundle_comun, _mapeo(doc.get("bundle")))
        for nombre, spec in _seccion(doc, "variables", ruta, base).items():
            defaults[nombre] = _valor_de_variable(spec)
        for target, definicion in _seccion(doc, "targets", ruta, base).items():
            definicion = definicion if isinstance(definicion, dict) else {}
            _fusionar(por_target.setdefault(target, {}), _mapeo(definicion.get("resources")))
            _fusionar(bundle_por_target.setdefault(target, {}), _mapeo(definicion.get("bundle")))
            for nombre, spec in _mapeo(definicion.get("variables")).items():
                valor = _valor_de_override(spec)
                if valor is not _SIN_OVERRIDE:
                    variables_por_target.setdefault(target, {})[nombre] = valor

    despliegues = {}
    for target in por_target or [SIN_TARGETS]:
        recursos = copy.deepcopy(comunes)
        _fusionar(recursos, por_target.get(target, {}))
        variables = {**defaults, **variables_por_target.get(target, {})}
        bundle = copy.deepcopy(bundle_comun)
        _fusionar(bundle, bundle_por_target.get(target, {}))
        if target != SIN_TARGETS:
            bundle["target"] = target
        despliegues[target] = _Despliegue(recursos=recursos, variables=variables, bundle=bundle)
    return despliegues


def _mapeo(valor: object) -> dict:
    return valor if isinstance(valor, dict) else {}


def _seccion(doc: dict, clave: str, ruta: str, base: str | None) -> dict:
    """`variables:` o `targets:` de un documento. Si no es un mapeo, el CLI (1.11) avisa
    («expected map») y descarta la sección; aquí sale con código 2, del lado visible, porque
    descartar en silencio unos targets es dejar de compararlos."""
    valor = doc.get(clave)
    if valor is None:
        return {}
    if not isinstance(valor, dict):
        donde = f"en la revisión base ({base})" if base else "en el cambio"
        raise ErrorDeProyecto(f"`{clave}` de {ruta} {donde} no es un mapeo de YAML.")
    return valor


def _valor_de_variable(spec: object) -> object:
    """El valor de una variable declarada en `variables:`, escrita como `x: valor` o como
    `x: {default: valor}`. Las variables `lookup` no se resuelven sin conexión: se quedan como
    referencia."""
    if isinstance(spec, dict):
        return spec.get("default") if "default" in spec else None
    return spec


#: Las claves con que se escribe una variable en su forma larga.
_CLAVES_DE_VARIABLE = frozenset({"default", "lookup", "description", "type"})

#: Un override que no cambia nada: el target conserva el default de la variable.
_SIN_OVERRIDE = object()


def _valor_de_override(spec: object) -> object:
    """El valor de una variable en `targets.<t>.variables`.

    Un dict es la forma larga (`{default: x}`, `{lookup: …}`) sólo si trae `default` o `lookup`
    —no los dos— y nada fuera de esas claves; si no, es el valor mismo de una variable compleja.
    Así lo lee el CLI (1.11): `cfg: {catalog: b}`, `cfg: {default: foo, catalog: b}` y
    `n: {default: x, lookup: …}` reemplazan el valor entero. Un override vacío (`n:`),
    `{default: null}` o `{lookup: null}` no cambia nada: el CLI conserva el default.
    """
    if spec is None:
        return _SIN_OVERRIDE
    if (
        isinstance(spec, dict)
        and ("default" in spec or "lookup" in spec)
        and set(spec) <= _CLAVES_DE_VARIABLE
    ):
        sin_default = spec.get("default") is None
        sin_lookup = spec.get("lookup") is None
        # `{default: null}` y `{lookup: null}` conservan el default; con las dos claves a la vez,
        # el CLI (1.11) toma el dict entero como valor.
        if sin_default and sin_lookup and not ("default" in spec and "lookup" in spec):
            return _SIN_OVERRIDE
        if "default" in spec and "lookup" in spec:
            return spec
        return spec.get("default")
    return spec


def _buscar(raiz: object, camino: list[str]) -> object:
    for paso in camino:
        if not isinstance(raiz, dict) or paso not in raiz:
            return None
        raiz = raiz[paso]
    return raiz


def _resolver(valor: object, despliegue: _Despliegue) -> object:
    """Sustituye las referencias que se puedan resolver; las demás se quedan como texto.

    Resuelve `${var.x}` (también con guion, anidadas y complejas por ruta: `${var.cfg.catalog}`),
    `${bundle.x}` y `${resources.<tipo>.<clave>.<campo>}`. Se repite hasta que el texto deja de
    cambiar, porque el valor de una variable puede llevar otra (`mf_${var.env}_silver`).
    """
    if not isinstance(valor, str):
        return valor
    contexto = {
        "var": despliegue.variables,
        "bundle": despliegue.bundle,
        "resources": despliegue.recursos,
    }

    def _valor(m: re.Match[str]) -> str:
        resuelto = _buscar(contexto, m.group(1).split("."))
        if resuelto is None or isinstance(resuelto, (dict, list)):
            return m.group(0)
        return str(resuelto)

    for _ in range(10):
        # Una referencia que es el valor entero conserva su tipo: `serverless: ${var.sl}` con
        # default `true` es el bool `True`, igual que `serverless: true`.
        completa = _REFERENCIA.fullmatch(valor)
        if completa:
            resuelto = _buscar(contexto, completa.group(1).split("."))
            if resuelto is not None and not isinstance(resuelto, (dict, list, str)):
                return resuelto
        nuevo = _REFERENCIA.sub(_valor, valor)
        if nuevo == valor:
            break
        valor = nuevo
        if len(valor) > _TOPE_DE_TEXTO:
            # Un ciclo con varias referencias crece exponencialmente: se para aquí, con lo ya
            # sustituido. Un valor largo legítimo ya quedó resuelto en esta vuelta.
            break
    return valor


#: Campos cuya `/` final normaliza el CLI (1.11, `normalize_slash`). El `storage` de un pipeline
#: NO está: ahí `dbfs:/a/` → `dbfs:/a` recrea.
CAMPOS_CON_BARRA_NORMALIZADA = frozenset({"storage_location", "storage_root"})


def _comparable(campo: str, valor: object) -> object:
    """Una ubicación con `/` final es la misma ubicación, en los campos que el CLI normaliza."""
    if campo in CAMPOS_CON_BARRA_NORMALIZADA and isinstance(valor, str):
        # Una sola barra: `x//` contra `x` no está verificado como la misma ubicación.
        return valor.removesuffix("/")
    return valor


def _corto(valor: object, largo: int = 120) -> str:
    """Un valor para el reporte, acotado: el resumen de un job de GitHub no pasa de 1 MiB."""
    texto = str(valor)
    return texto if len(texto) <= largo else f"{texto[: largo - 1]}…"


def _cambio(a: object, b: object) -> str:
    """`a` → `b`, acotados. Si al acortarlos se ven iguales, se dice que no lo son."""
    corto_a, corto_b = _corto(a), _corto(b)
    acortado = corto_a != str(a) or corto_b != str(b)
    nota = (
        " (los valores difieren después de lo que se muestra)"
        if acortado and corto_a == corto_b
        else ""
    )
    return f"`{corto_a}` → `{corto_b}`{nota}"


def _en(targets: list[str]) -> str:
    """` en dev, qa`, o nada si el bundle no declara targets."""
    nombres = [t for t in targets if t != SIN_TARGETS]
    return f" en {', '.join(nombres)}" if nombres else ""


def _orden_de_tipo(tipo: str) -> tuple[int, str]:
    return (0 if tipo == "pipelines" else 2 if tipo in TIPOS_SIN_DATOS else 1, tipo)


def _congelar(valor: object) -> object:
    """Un valor que sirva de llave: un dict o una lista (`catalog: {x: 1}`) se compara por su
    JSON. Sin esto, `recrean` tronaba con `unhashable type`."""
    if isinstance(valor, (dict, list)):
        return json.dumps(valor, sort_keys=True, default=str)
    return valor


def _anotar(destino: dict, clave: tuple, target: str) -> None:
    donde = destino.setdefault(clave, [])
    if target not in donde:
        donde.append(target)


def revisar_recursos(raiz: Path, base: str, reporte: Reporte, docs: str) -> None:
    raices_ahora = _raices(raiz, None)
    ahora = _despliegues(raiz, None, raices_ahora[0] if raices_ahora else None)
    # Con dos raíces en la base, cualquiera pudo ser la del último deploy: se compara contra
    # las dos, y basta con que una difiera. Una que no se puede leer (YAML roto, glob inválido)
    # nunca se desplegó, porque el CLI tampoco la lee: se salta, para no bloquear el PR que la
    # quita. Si no se puede leer ninguna, es un error.
    raices_antes = _raices(raiz, base) or [None]
    antes_posibles, errores = [], []
    for raiz_antes in raices_antes:
        try:
            antes_posibles.append(_despliegues(raiz, base, raiz_antes))
        except ErrorDeProyecto as exc:
            if len(raices_antes) == 1:
                raise
            errores.append(exc)
    if not antes_posibles:
        raise errores[0]

    desaparecen: dict[tuple[str, str], list[str]] = {}
    recrean: dict[tuple[str, str, str, object, object], list[str]] = {}
    for antes in antes_posibles:
        # Un target que aparece o desaparece entero no borra nada al desplegar: nadie despliega
        # a un target que no existe. Se comparan los que existen en las dos revisiones.
        for target in [t for t in ahora if t in antes]:
            viejo, nuevo = antes[target], ahora[target]
            for tipo, definiciones in viejo.recursos.items():
                if not isinstance(definiciones, dict):
                    continue
                actuales = nuevo.recursos.get(tipo) or {}
                for clave in definiciones:
                    if clave not in actuales:
                        _anotar(desaparecen, (tipo, clave), target)
                        continue
                    for campo in CAMPOS_QUE_RECREAN_POR_TIPO.get(tipo, ()):
                        a = _congelar(_resolver(_mapeo(definiciones[clave]).get(campo), viejo))
                        b = _congelar(_resolver(_mapeo(actuales[clave]).get(campo), nuevo))
                        if _comparable(campo, a) != _comparable(campo, b):
                            _anotar(recrean, (tipo, clave, campo, a, b), target)

    for (tipo, clave), donde in sorted(desaparecen.items(), key=lambda x: _orden_de_tipo(x[0][0])):
        nombre = NOMBRE_DEL_TIPO.get(tipo, f"recurso {tipo}")
        titulo = f"El {nombre} `{clave}` desaparece{_en(donde)}"
        if tipo in TIPOS_SIN_DATOS:
            reporte.add(
                "AVISO", titulo, "No borra datos, pero si estaba programado, deja de correr."
            )
        elif tipo == "pipelines":
            reporte.add(
                "DESTRUCTIVO",
                titulo,
                CONSECUENCIA_DE_BORRAR[tipo],
                remedio=(
                    "Si solo lo estás renombrando, no lo borres: renombra la clave y amarra la "
                    "nueva al pipeline existente con "
                    f"`databricks bundle deployment bind <clave> <pipeline-id>`. Ver {docs}."
                ),
            )
        else:
            reporte.add(
                "DESTRUCTIVO",
                titulo,
                CONSECUENCIA_DE_BORRAR.get(
                    tipo,
                    "El siguiente deploy lo borra del workspace. Lo que no esté en el repo "
                    "(datos, historial, cambios hechos en la interfaz) se pierde.",
                ),
                remedio=(
                    f"Si es lo que quieres, etiqueta el PR con `{ETIQUETA_DESTRUCCION}`. El deploy "
                    "automático nunca pasa `--auto-approve`: si el bundle pide aprobación, el "
                    "deploy del merge falla hasta que alguien lo lance con `allow-destructive`. "
                    "Para sacarlo del bundle sin borrarlo, `databricks bundle deployment unbind` "
                    f"antes del merge. Ver {docs}."
                ),
            )

    for (tipo, clave, campo, a, b), donde in recrean.items():
        nombre = NOMBRE_DEL_TIPO.get(tipo, f"recurso {tipo}")
        titulo = f"El {nombre} `{clave}` cambia `{campo}`{_en(donde)}"
        if tipo == "pipelines":
            reporte.add(
                "DESTRUCTIVO",
                titulo,
                f"{_cambio(a, b)}. Cambiar este campo obliga a RECREAR el pipeline, "
                "y al recrearlo se borran sus materialized views y streaming tables.",
                remedio=(
                    "Si el objetivo es mover tablas y no perderlas, considera "
                    "`ALTER STREAMING TABLE ... "
                    'SET TBLPROPERTIES("pipelines.pipelineId"=...)`. '
                    f"Ver {docs}."
                ),
            )
        else:
            reporte.add(
                "DESTRUCTIVO",
                titulo,
                f"{_cambio(a, b)}. Este campo dice dónde vive el {nombre}: "
                "cambiarlo puede obligar "
                f"a RECREARLO. {CONSECUENCIA_DE_BORRAR.get(tipo, '')}".rstrip(),
                remedio=(
                    f"Si es lo que quieres, etiqueta el PR con `{ETIQUETA_DESTRUCCION}`. "
                    f"Ver {docs}."
                ),
            )


# --------------------------------------------------------------------------------------------
# B. Tablas declaradas (tables.lock)
# --------------------------------------------------------------------------------------------


def _tablas_de_lock(texto: str | None) -> set[str]:
    if texto is None:
        return set()
    return {
        ln.strip() for ln in texto.splitlines() if ln.strip() and not ln.lstrip().startswith("#")
    }


def _nombres_retirados(raiz: Path) -> dict[str, str]:
    """{nombre cualificado: motivo} de las tablas que el repo marcó como retiradas.

    Solo aplica a repos que llevan contrato y declaran `retired_provider`. Sin él, no hay forma de
    distinguir una tabla retirada a propósito de una que se cayó del pipeline por descuido, y
    ambas se reportan como huérfanas — que es el default prudente.
    """
    proveedor = cargar_proveedor(raiz, "retired_provider")
    if proveedor is None:
        return {}
    return {str(k): str(v) for k, v in dict(proveedor()).items()}


def revisar_tablas(raiz: Path, base: str, reporte: Reporte, lock: Path, docs: str) -> None:
    if not lock.is_file():
        reporte.add(
            "AVISO",
            "No hay `tables.lock`",
            "Sin él no se puede detectar qué tablas quita un PR. Genéralo con `gen-tables-lock`.",
        )
        return

    antes = _tablas_de_lock(_leer_en_base(raiz, base, lock.name))
    ahora = _tablas_de_lock(lock.read_text(encoding="utf-8"))

    quitadas = sorted(antes - ahora)
    if not quitadas:
        return

    # Distinguir "retirada explícitamente" de "solo apagada" es la diferencia entre una destrucción
    # deliberada y una tabla que se queda colgada para siempre. Se reportan por separado.
    retiradas = _nombres_retirados(raiz)
    con_retiro = [t for t in quitadas if t in retiradas]
    sin_retiro = [t for t in quitadas if t not in retiradas]

    if sin_retiro:
        reporte.add(
            "HUERFANA",
            f"{len(sin_retiro)} tabla(s) dejan de construirse",
            "\n".join(f"  {t} → quedará INACTIVA" for t in sin_retiro)
            + "\n\nSeguirán consultables pero NO se actualizarán, y **no se borran solas**.",
            remedio=(
                f"Si quieres conservarlas así, etiqueta el PR con `{ETIQUETA_HUERFANAS}`.\n"
                "Si quieres DESTRUIRLAS, hace falta un `DROP TABLE` explícito ejecutado por la "
                "identidad dueña de las tablas — las posee el service principal del pipeline, así "
                f"que una persona no puede borrarlas. Ver {docs}."
            ),
        )

    if con_retiro:
        reporte.add(
            "DESTRUCTIVO",
            f"{len(con_retiro)} tabla(s) marcadas para DESTRUIRSE",
            "\n".join(f"  {t} → {retiradas[t]}" for t in con_retiro)
            + "\n\nSe borrarán al vencer su periodo de gracia. `UNDROP` da 7 días después.",
            remedio=f"Si es correcto, etiqueta el PR con `{ETIQUETA_DESTRUCCION}`.",
        )


# --------------------------------------------------------------------------------------------
# Salida
# --------------------------------------------------------------------------------------------


def render(reporte: Reporte, etiquetas: set[str], modo: str, docs: str) -> str:
    if not reporte.hallazgos:
        return (
            "### Análisis de cambios ✅\n\n"
            "Este cambio no borra recursos ni deja tablas inactivas.\n"
        )

    lineas = ["### Análisis de cambios", ""]

    for severidad, titulo, icono in (
        ("DESTRUCTIVO", "Se van a DESTRUIR datos", "🔴"),
        ("HUERFANA", "Tablas que quedarán inactivas", "🟡"),
        ("AVISO", "Avisos", "ℹ️"),
    ):
        grupo = reporte.por_severidad(severidad)
        if not grupo:
            continue
        lineas += [f"#### {icono} {titulo}", ""]
        for h in grupo:
            lineas += [f"**{h.titulo}**", "", "```", h.detalle, "```", ""]
            if h.remedio:
                lineas += [h.remedio, ""]

    if modo == "pr":
        lineas += ["#### Cómo desbloquear", ""]
        for etiqueta, aplica in (
            (ETIQUETA_DESTRUCCION, reporte.destructivo),
            (ETIQUETA_HUERFANAS, reporte.huerfanas),
        ):
            if aplica:
                estado = "✅ puesta" if etiqueta in etiquetas else "❌ falta"
                lineas.append(f"- Etiqueta `{etiqueta}` — {estado}")
        lineas += [
            "",
            "Poner la etiqueta deja constancia de que fue una decisión y no un descuido.",
            "",
        ]
    else:
        lineas += [
            "#### Antes de aprobar",
            "",
            "Si vas a aprobar un despliegue **destructivo**, confirma que lo de arriba es lo que",
            "esperabas. El despliegue solo lo ejecuta si alguien marcó `allow-destructive` al",
            "lanzar el workflow; si no, se detiene solo.",
            "",
            f"Alternativas que evitan destruir: {docs}.",
            "",
        ]

    return "\n".join(lineas)


def main() -> int:
    args = _parse_args()

    try:
        raiz = resolver_raiz(args.root)
    except ErrorDeProyecto as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if (error := _verificar_base(raiz, args.base)) is not None:
        print(f"error: {error}", file=sys.stderr)
        return 2

    reporte = Reporte()
    try:
        revisar_recursos(raiz, args.base, reporte, args.docs)
        revisar_tablas(raiz, args.base, reporte, args.lock or (raiz / "tables.lock"), args.docs)
    except ErrorDeProyecto as exc:
        # Un proveedor roto no puede degradar a "no encontré nada": eso convertiría un error de
        # configuración en un visto bueno.
        print(f"error: {exc}", file=sys.stderr)
        return 2

    etiquetas = {e.strip() for e in (args.labels or "").split(",") if e.strip()}
    resumen = render(reporte, etiquetas, args.mode, args.docs)

    print(resumen)
    if args.summary_file:
        with open(args.summary_file, "a", encoding="utf-8") as fh:
            fh.write(resumen + "\n")

    if args.output_file:
        with open(args.output_file, "a", encoding="utf-8") as fh:
            fh.write(f"destructive={str(reporte.destructivo).lower()}\n")
            fh.write(f"orphaned={str(reporte.huerfanas).lower()}\n")

    if args.mode == "report":
        # Nunca falla: es el job que informa a quien va a aprobar. Teñir de rojo la corrida aquí
        # impediría llegar a los jobs de deploy, que es justo lo que se quiere permitir.
        return 0

    faltantes = []
    if reporte.destructivo and ETIQUETA_DESTRUCCION not in etiquetas:
        faltantes.append(ETIQUETA_DESTRUCCION)
    if reporte.huerfanas and ETIQUETA_HUERFANAS not in etiquetas:
        faltantes.append(ETIQUETA_HUERFANAS)

    if faltantes:
        print(f"\nerror: faltan etiquetas en el PR: {', '.join(faltantes)}", file=sys.stderr)
        return 1

    if reporte.hallazgos:
        print("\nHallazgos aceptados por etiqueta.")
    return 0


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--base", default="origin/main", help="Revisión contra la que comparar.")
    parser.add_argument("--mode", choices=["pr", "report"], default="pr")
    parser.add_argument("--labels", default="", help="Etiquetas del PR, separadas por coma.")
    parser.add_argument(
        "--root", type=Path, default=None, help="Raíz del repo (default: la de git)."
    )
    parser.add_argument("--lock", type=Path, default=None, help="Default: <root>/tables.lock")
    parser.add_argument(
        "--docs",
        default="la documentación de acciones destructivas del repo",
        help="Dónde están documentadas las alternativas. Se cita en los remedios.",
    )
    parser.add_argument("--summary-file", default=None, help="Ruta de GITHUB_STEP_SUMMARY.")
    parser.add_argument("--output-file", default=None, help="Ruta de GITHUB_OUTPUT.")
    return parser.parse_args()


if __name__ == "__main__":
    raise SystemExit(main())
