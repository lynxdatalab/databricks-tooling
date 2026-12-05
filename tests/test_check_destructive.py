"""Pruebas de la compuerta de cambios destructivos.

Cubren los cuatro casos del docstring del módulo, más el que no estaba cubierto en ninguna copia
anterior de la herramienta: una revisión base irresoluble debe FALLAR, no pasar en verde.
"""

from __future__ import annotations

import sys

import pytest

from lakehouse_tooling.check_destructive import main

from .conftest import RepoFalso


def correr(repo: RepoFalso, *args: str, monkeypatch: pytest.MonkeyPatch) -> int:
    monkeypatch.setattr(
        sys, "argv", ["check-destructive", "--root", str(repo.raiz), "--base", "HEAD~1", *args]
    )
    return main()


# --------------------------------------------------------------------------------------------
# El caso sano
# --------------------------------------------------------------------------------------------


def test_un_cambio_aditivo_pasa(repo, monkeypatch, capsys):
    repo.escribir("pipelines/silver/ventas.py", "\nimport dlt\n\n# un comentario nuevo\n")
    repo.commit("cambio inocuo")
    assert correr(repo, monkeypatch=monkeypatch) == 0
    assert "✅" in capsys.readouterr().out


# --------------------------------------------------------------------------------------------
# Caso 1 — tablas que dejan de construirse
# --------------------------------------------------------------------------------------------


def test_quitar_una_tabla_del_lock_es_huerfana_y_bloquea(repo, monkeypatch, capsys):
    """El caso por el que existe la herramienta: el CLI de Databricks no dice nada de esto."""
    repo.escribir("tables.lock", "{catalog_silver}.ventas.pedidos\n")
    repo.commit("quitar clientes")

    assert correr(repo, monkeypatch=monkeypatch) == 1
    salida = capsys.readouterr()
    assert "{catalog_silver}.ventas.clientes" in salida.out
    assert "INACTIVA" in salida.out
    assert "acepta-tablas-inactivas" in salida.err


def test_la_etiqueta_desbloquea(repo, monkeypatch):
    repo.escribir("tables.lock", "{catalog_silver}.ventas.pedidos\n")
    repo.commit("quitar clientes")
    assert correr(repo, "--labels", "acepta-tablas-inactivas", monkeypatch=monkeypatch) == 0


# --------------------------------------------------------------------------------------------
# Caso 2 — campos que fuerzan recreación
# --------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("original", "nuevo"),
    [
        ("catalog: ${var.catalog_silver}", "catalog: ${var.catalog_gold}"),
        ("schema: ventas", "schema: ventas_v2"),
        ("serverless: true", "serverless: false"),
    ],
)
def test_cambiar_un_campo_que_recrea_es_destructivo(repo, monkeypatch, capsys, original, nuevo):
    ruta = "resources/pipeline_silver_ventas.yml"
    texto = (repo.raiz / ruta).read_text(encoding="utf-8")
    repo.escribir(ruta, texto.replace(original, nuevo))
    repo.commit("mover el pipeline")

    assert correr(repo, monkeypatch=monkeypatch) == 1
    assert "RECREAR" in capsys.readouterr().out


# --------------------------------------------------------------------------------------------
# Caso 3 — el recurso desaparece
# --------------------------------------------------------------------------------------------


def test_borrar_el_pipeline_es_destructivo_y_sugiere_bind(repo, monkeypatch, capsys):
    repo.borrar("resources/pipeline_silver_ventas.yml")
    repo.commit("borrar el pipeline")

    assert correr(repo, monkeypatch=monkeypatch) == 1
    salida = capsys.readouterr().out
    assert "`silver_ventas` desaparece" in salida
    assert "bundle deployment bind" in salida


def test_borrar_un_job_solo_avisa(repo, monkeypatch, capsys):
    """Un job no guarda datos: bloquear el PR por eso sería ruido."""
    ruta = "resources/pipeline_silver_ventas.yml"
    texto = (repo.raiz / ruta).read_text(encoding="utf-8")
    repo.escribir(ruta, texto.split("  jobs:")[0])
    repo.commit("quitar el job")

    assert correr(repo, monkeypatch=monkeypatch) == 0
    assert "`batch` desaparece" in capsys.readouterr().out


# --------------------------------------------------------------------------------------------
# Caso 4 — retiro deliberado (repos con contrato)
# --------------------------------------------------------------------------------------------


def _con_proveedor_de_retiros(repo: RepoFalso) -> None:
    repo.escribir(
        "pyproject.toml",
        '[project]\nname = "demo"\nversion = "0"\n\n'
        "[tool.lakehouse-tooling]\n"
        'retired_provider = "contrato_retiros:retiradas"\n',
    )
    repo.escribir(
        "src/contrato_retiros.py",
        "def retiradas():\n"
        "    return {'{catalog_silver}.ventas.clientes':"
        " 'a partir de 2026-09-01 — ya no se usa'}\n",
    )


def test_una_tabla_retirada_a_proposito_es_destructiva_no_huerfana(repo, monkeypatch, capsys):
    _con_proveedor_de_retiros(repo)
    repo.escribir("tables.lock", "{catalog_silver}.ventas.pedidos\n")
    repo.commit("retirar clientes")

    assert correr(repo, monkeypatch=monkeypatch) == 1
    salida = capsys.readouterr()
    assert "marcadas para DESTRUIRSE" in salida.out
    assert "ya no se usa" in salida.out
    # Es destrucción deliberada: pide la etiqueta fuerte, no la de tablas inactivas.
    assert "acepta-destruccion" in salida.err
    assert "acepta-tablas-inactivas" not in salida.err


def test_sin_proveedor_una_tabla_quitada_sigue_siendo_huerfana(repo, monkeypatch, capsys):
    """El default prudente: sin forma de saber si fue a propósito, se asume que no."""
    repo.escribir("tables.lock", "{catalog_silver}.ventas.pedidos\n")
    repo.commit("quitar clientes")

    assert correr(repo, monkeypatch=monkeypatch) == 1
    assert "acepta-tablas-inactivas" in capsys.readouterr().err


# --------------------------------------------------------------------------------------------
# Modos y fallos de entorno
# --------------------------------------------------------------------------------------------


def test_modo_report_nunca_falla_y_expone_los_outputs(repo, monkeypatch, tmp_path):
    """Si `analizar` fallara, la corrida no llegaría a los jobs de deploy que debe habilitar."""
    repo.borrar("resources/pipeline_silver_ventas.yml")
    repo.commit("borrar el pipeline")

    salida = tmp_path / "github_output"
    codigo = correr(repo, "--mode", "report", "--output-file", str(salida), monkeypatch=monkeypatch)
    assert codigo == 0
    assert "destructive=true" in salida.read_text(encoding="utf-8")


def test_una_base_irresoluble_falla_con_codigo_2(repo, monkeypatch, capsys):
    """ "No pude ver el antes" NO es "no cambió nada" — es justo el silencio que hay que evitar."""
    monkeypatch.setattr(
        sys, "argv", ["check-destructive", "--root", str(repo.raiz), "--base", "no/existe"]
    )
    assert main() == 2
    assert "fetch-depth: 0" in capsys.readouterr().err


def test_sin_tables_lock_avisa_pero_no_bloquea(repo, monkeypatch, capsys):
    repo.borrar("tables.lock")
    repo.commit("sin lock")
    assert correr(repo, monkeypatch=monkeypatch) == 0
    assert "No hay `tables.lock`" in capsys.readouterr().out


# --------------------------------------------------------------------------------------------
# Caso 3, en cualquier forma de declarar: por target, en databricks.yml, y de cualquier tipo
#
# Hasta el 04/12/2026 la herramienta sólo leía el `resources:` de primer nivel de
# `resources/*.yml`, y sólo de pipelines y jobs. demo#17 quitó un dashboard declarado en
# `targets.dev`: el PR pasó en verde y el deploy de dev falló con «requires destructive actions».
# --------------------------------------------------------------------------------------------

BUNDLE_TRES_TARGETS = """
bundle:
  name: demo
include:
  - resources/*.yml
variables:
  catalog_silver:
    default: cat_dev_silver
targets:
  dev:
    default: true
  qa:
    variables:
      catalog_silver: cat_qa_silver
  prod:
    variables:
      catalog_silver: cat_prod_silver
"""

DASHBOARD_SOLO_DEV = """
targets:
  dev:
    resources:
      dashboards:
        practica:
          display_name: Práctica
          file_path: ../src/dashboards/practica.lvdash.json
"""


@pytest.fixture
def bundle(repo: RepoFalso) -> RepoFalso:
    """El repo de siempre, con un `databricks.yml` de tres targets."""
    repo.escribir("databricks.yml", BUNDLE_TRES_TARGETS)
    repo.commit("bundle con tres targets")
    return repo


def test_quitar_un_dashboard_declarado_en_un_target_es_destructivo(bundle, monkeypatch, capsys):
    bundle.escribir("resources/dashboard_practica.yml", DASHBOARD_SOLO_DEV)
    bundle.commit("agregar dashboard")
    bundle.borrar("resources/dashboard_practica.yml")
    bundle.commit("quitar dashboard")

    assert correr(bundle, monkeypatch=monkeypatch) == 1
    salida = capsys.readouterr()
    assert "El dashboard `practica` desaparece" in salida.out
    assert "en dev" in salida.out
    assert "acepta-destruccion" in salida.err


def test_la_etiqueta_desbloquea_el_retiro_de_un_dashboard(bundle, monkeypatch, capsys):
    bundle.escribir("resources/dashboard_practica.yml", DASHBOARD_SOLO_DEV)
    bundle.commit("agregar dashboard")
    bundle.borrar("resources/dashboard_practica.yml")
    bundle.commit("quitar dashboard")

    assert correr(bundle, "--labels", "acepta-destruccion", monkeypatch=monkeypatch) == 0
    # Sin esto la prueba pasaría también si la detección no existiera.
    assert "El dashboard `practica` desaparece" in capsys.readouterr().out


def test_quitar_un_pipeline_declarado_solo_en_un_target_es_destructivo(bundle, monkeypatch, capsys):
    bundle.escribir(
        "resources/pipeline_solo_dev.yml",
        "targets:\n  dev:\n    resources:\n      pipelines:\n        solo_dev:\n"
        "          catalog: ${var.catalog_silver}\n          schema: pruebas\n",
    )
    bundle.commit("pipeline sólo en dev")
    bundle.borrar("resources/pipeline_solo_dev.yml")
    bundle.commit("quitarlo")

    assert correr(bundle, monkeypatch=monkeypatch) == 1
    salida = capsys.readouterr().out
    assert "El pipeline `solo_dev` desaparece" in salida
    assert "en dev" in salida


def test_un_override_de_target_que_cambia_el_catalogo_recrea(bundle, monkeypatch, capsys):
    texto = (bundle.raiz / "databricks.yml").read_text(encoding="utf-8")
    bundle.escribir(
        "databricks.yml",
        texto.replace(
            "  qa:\n",
            "  qa:\n    resources:\n      pipelines:\n        silver_ventas:\n"
            "          catalog: otro_catalogo\n",
        ),
    )
    bundle.commit("override en qa")

    assert correr(bundle, monkeypatch=monkeypatch) == 1
    salida = capsys.readouterr().out
    assert "cambia `catalog`" in salida
    assert "RECREAR" in salida
    assert "en qa" in salida
    assert "en dev" not in salida


def test_cambiar_la_variable_del_catalogo_en_un_target_recrea(bundle, monkeypatch, capsys):
    """El texto del recurso no cambia (`${var.catalog_silver}`), pero el valor en qa sí."""
    texto = (bundle.raiz / "databricks.yml").read_text(encoding="utf-8")
    bundle.escribir("databricks.yml", texto.replace("cat_qa_silver", "cat_qa_silver_v2"))
    bundle.commit("mover qa de catálogo")

    assert correr(bundle, monkeypatch=monkeypatch) == 1
    salida = capsys.readouterr().out
    assert "`cat_qa_silver` → `cat_qa_silver_v2`" in salida
    assert "en qa" in salida


@pytest.mark.parametrize("tipo", ["volumes", "schemas", "registered_models", "tipo_que_no_existe"])
def test_quitar_un_recurso_de_cualquier_otro_tipo_es_destructivo(bundle, monkeypatch, capsys, tipo):
    """Un tipo que la herramienta no conoce también cuenta: ante la duda, el lado visible."""
    bundle.escribir("resources/otro.yml", f"resources:\n  {tipo}:\n    algo:\n      name: algo\n")
    bundle.commit(f"agregar {tipo}")
    bundle.borrar("resources/otro.yml")
    bundle.commit(f"quitar {tipo}")

    assert correr(bundle, monkeypatch=monkeypatch) == 1
    salida = capsys.readouterr()
    assert "`algo` desaparece" in salida.out
    assert "en dev, qa, prod" in salida.out
    assert "acepta-destruccion" in salida.err


def test_quitar_un_job_de_un_target_solo_avisa(bundle, monkeypatch, capsys):
    bundle.escribir(
        "resources/job_dev.yml",
        "targets:\n  dev:\n    resources:\n      jobs:\n        refresco:\n          name: r\n",
    )
    bundle.commit("job sólo en dev")
    bundle.borrar("resources/job_dev.yml")
    bundle.commit("quitarlo")

    assert correr(bundle, monkeypatch=monkeypatch) == 0
    assert "El job `refresco` desaparece" in capsys.readouterr().out


def test_mover_un_dashboard_a_un_solo_target_lo_quita_de_los_demas(bundle, monkeypatch, capsys):
    bundle.escribir(
        "resources/dashboard_practica.yml",
        "resources:\n  dashboards:\n    practica:\n      display_name: Práctica\n",
    )
    bundle.commit("dashboard en todos los targets")
    bundle.escribir("resources/dashboard_practica.yml", DASHBOARD_SOLO_DEV)
    bundle.commit("dejarlo sólo en dev")

    assert correr(bundle, monkeypatch=monkeypatch) == 1
    salida = capsys.readouterr().out
    assert "El dashboard `practica` desaparece" in salida
    assert "en qa, prod" in salida


def test_un_recurso_declarado_en_databricks_yml_tambien_cuenta(bundle, monkeypatch, capsys):
    texto = (bundle.raiz / "databricks.yml").read_text(encoding="utf-8")
    bundle.escribir(
        "databricks.yml",
        texto + "resources:\n  dashboards:\n    en_raiz:\n      display_name: x\n",
    )
    bundle.commit("dashboard en databricks.yml")
    bundle.escribir("databricks.yml", texto)
    bundle.commit("quitarlo")

    assert correr(bundle, monkeypatch=monkeypatch) == 1
    assert "El dashboard `en_raiz` desaparece" in capsys.readouterr().out


def test_un_cambio_inocuo_con_targets_no_reporta_nada(bundle, monkeypatch, capsys):
    """Los overrides de target que no cambian nada no pueden producir hallazgos."""
    texto = (bundle.raiz / "databricks.yml").read_text(encoding="utf-8")
    bundle.escribir(
        "databricks.yml",
        texto.replace(
            "  dev:\n    default: true\n",
            "  dev:\n    default: true\n    resources:\n      pipelines:\n"
            "        silver_ventas:\n          development: true\n",
        ),
    )
    bundle.commit("override inocuo en dev")
    bundle.escribir("resources/dashboard_practica.yml", DASHBOARD_SOLO_DEV)
    bundle.commit("agregar un dashboard")

    assert correr(bundle, monkeypatch=monkeypatch) == 0
    assert "✅" in capsys.readouterr().out


# --------------------------------------------------------------------------------------------
# Las formas de declarar que encontró la revisión independiente del 04/12/2026. Cada una salía en
# verde quitando un recurso.
# --------------------------------------------------------------------------------------------

DASHBOARD_TOP = "resources:\n  dashboards:\n    tablero:\n      display_name: x\n"


def _quitar(repo: RepoFalso, ruta: str, contenido: str = DASHBOARD_TOP) -> None:
    repo.escribir(ruta, contenido)
    repo.commit("agregar")
    repo.borrar(ruta)
    repo.commit("quitar")


def test_un_include_con_punto_barra_se_lee(repo, monkeypatch, capsys):
    repo.escribir("databricks.yml", "bundle:\n  name: demo\ninclude:\n  - ./resources/*.yml\n")
    repo.commit("include con ./")
    _quitar(repo, "resources/d.yml")
    assert correr(repo, monkeypatch=monkeypatch) == 1
    assert "`tablero` desaparece" in capsys.readouterr().out


def test_un_archivo_con_nombre_no_ascii_se_lee(bundle, monkeypatch, capsys):
    _quitar(bundle, "resources/tablero_práctica.yml")
    assert correr(bundle, monkeypatch=monkeypatch) == 1
    assert "`tablero` desaparece" in capsys.readouterr().out


def test_databricks_yaml_tambien_es_la_raiz_del_bundle(repo, monkeypatch, capsys):
    repo.escribir(
        "databricks.yaml",
        "bundle:\n  name: demo\ntargets:\n  prod:\n    resources:\n      dashboards:\n"
        "        solo_prod:\n          display_name: x\n",
    )
    repo.commit("raíz .yaml")
    repo.escribir("databricks.yaml", "bundle:\n  name: demo\ntargets:\n  prod: {}\n")
    repo.commit("quitar")
    assert correr(repo, monkeypatch=monkeypatch) == 1
    assert "`solo_prod` desaparece en prod" in capsys.readouterr().out


def test_doble_asterisco_es_un_solo_nivel_como_en_el_cli(repo, monkeypatch, capsys):
    """El CLI (1.11) trata `**` como `*`: `resources/**/*.yml` no lee `resources/a.yml`."""
    repo.escribir("databricks.yml", "bundle:\n  name: demo\ninclude:\n  - resources/**/*.yml\n")
    repo.commit("include con **")
    _quitar(repo, "resources/d.yml")
    assert correr(repo, monkeypatch=monkeypatch) == 0
    assert "desaparece" not in capsys.readouterr().out


def test_sin_include_el_cli_no_lee_resources(repo, monkeypatch, capsys):
    repo.escribir("databricks.yml", "bundle:\n  name: demo\n")
    repo.commit("bundle sin include")
    _quitar(repo, "resources/d.yml")
    assert correr(repo, monkeypatch=monkeypatch) == 0
    assert "desaparece" not in capsys.readouterr().out


@pytest.mark.parametrize(
    ("variables_antes", "variables_despues", "campo"),
    [
        # Anidada: el valor de qa se arma con otra variable.
        (
            "  env:\n    default: dev\n  cat:\n    default: mf_${var.env}_silver\n",
            "  env:\n    default: dev2\n  cat:\n    default: mf_${var.env}_silver\n",
            "${var.cat}",
        ),
        # Con guion en el nombre.
        ("  cat-x:\n    default: a\n", "  cat-x:\n    default: b\n", "${var.cat-x}"),
        # Compleja, leída por ruta.
        (
            "  cfg:\n    type: complex\n    default:\n      catalog: a\n",
            "  cfg:\n    type: complex\n    default:\n      catalog: b\n",
            "${var.cfg.catalog}",
        ),
    ],
)
def test_una_variable_que_cambia_de_valor_por_cualquier_camino_recrea(
    repo, monkeypatch, capsys, variables_antes, variables_despues, campo
):
    plantilla = (
        "bundle:\n  name: demo\ninclude:\n  - resources/*.yml\nvariables:\nVARIABLES"
        "resources:\n  pipelines:\n    p:\n      catalog: " + campo + "\n      schema: s\n"
    )
    repo.escribir("databricks.yml", plantilla.replace("VARIABLES", variables_antes))
    repo.commit("antes")
    repo.escribir("databricks.yml", plantilla.replace("VARIABLES", variables_despues))
    repo.commit("después")
    assert correr(repo, monkeypatch=monkeypatch) == 1
    assert "cambia `catalog`" in capsys.readouterr().out


def test_el_nombre_del_bundle_y_las_referencias_a_recursos_se_resuelven(repo, monkeypatch, capsys):
    plantilla = (
        "bundle:\n  name: {nombre}\nresources:\n  schemas:\n    sch:\n      name: {esquema}\n"
        "      catalog_name: c\n  pipelines:\n    p:\n      catalog: ${{bundle.name}}\n"
        "      schema: ${{resources.schemas.sch.name}}\n"
    )
    repo.escribir("databricks.yml", plantilla.format(nombre="a", esquema="s1"))
    repo.commit("antes")
    repo.escribir("databricks.yml", plantilla.format(nombre="b", esquema="s2"))
    repo.commit("después")
    assert correr(repo, monkeypatch=monkeypatch) == 1
    salida = capsys.readouterr().out
    assert "`a` → `b`" in salida
    # Del pipeline, no del esquema: el esquema también cambia `name` y también imprime `s1` → `s2`.
    assert "El pipeline `p` cambia `schema`" in salida


@pytest.mark.parametrize("roto_en", ["base", "cambio"])
def test_un_yaml_roto_no_degrada_a_sin_hallazgos(bundle, monkeypatch, capsys, roto_en):
    """«No pude leer el bundle» es un error, no un visto bueno."""
    if roto_en == "base":
        bundle.escribir("resources/d.yml", DASHBOARD_TOP + "  : [roto\n")
        bundle.commit("yaml roto en la base")
        bundle.borrar("resources/d.yml")
    else:
        bundle.escribir("resources/d.yml", DASHBOARD_TOP)
        bundle.commit("dashboard")
        bundle.escribir("resources/d.yml", "resources: [roto\n")
    bundle.commit("cambio")
    assert correr(bundle, monkeypatch=monkeypatch) == 2
    assert "resources/d.yml" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("tipo", "campo"),
    [("volumes", "catalog_name"), ("volumes", "schema_name"), ("schemas", "catalog_name")],
)
def test_cambiar_un_campo_que_recrea_un_volumen_o_esquema(bundle, monkeypatch, capsys, tipo, campo):
    plantilla = f"resources:\n  {tipo}:\n    v:\n      name: v\n      {campo}: {{valor}}\n"
    bundle.escribir("resources/v.yml", plantilla.format(valor="a"))
    bundle.commit("antes")
    bundle.escribir("resources/v.yml", plantilla.format(valor="b"))
    bundle.commit("después")
    assert correr(bundle, monkeypatch=monkeypatch) == 1
    assert f"cambia `{campo}`" in capsys.readouterr().out


# --------------------------------------------------------------------------------------------
# Segunda revisión independiente del 04/12/2026: más formas que el CLI lee y la herramienta no, y
# cambios que la herramienta marcaba sin que el deploy recreara nada.
# --------------------------------------------------------------------------------------------


@pytest.mark.parametrize("raiz", ["bundle.yml", "bundle.yaml"])
def test_bundle_yml_tambien_es_la_raiz_del_bundle(repo, monkeypatch, capsys, raiz):
    repo.escribir(
        raiz,
        "bundle:\n  name: demo\ntargets:\n  prod:\n    resources:\n      dashboards:\n"
        "        solo_prod:\n          display_name: x\n",
    )
    repo.commit("raíz")
    repo.escribir(raiz, "bundle:\n  name: demo\ntargets:\n  prod: {}\n")
    repo.commit("quitar")
    assert correr(repo, monkeypatch=monkeypatch) == 1
    assert "`solo_prod` desaparece en prod" in capsys.readouterr().out


@pytest.mark.parametrize(
    "patron",
    [
        "resources/[a-z]*.yml",
        "resources/[^x]*.yml",
        "resources/./*.yml",
        "resources//*.yml",
        "resources/sub/../*.yml",
    ],
)
def test_un_include_con_clases_o_ruta_sin_limpiar_se_lee(repo, monkeypatch, capsys, patron):
    """El CLI limpia la ruta del `include` y acepta las clases del glob de Go (visto con 1.11)."""
    repo.escribir("databricks.yml", f'bundle:\n  name: demo\ninclude:\n  - "{patron}"\n')
    repo.commit("include")
    _quitar(repo, "resources/d.yml")
    assert correr(repo, monkeypatch=monkeypatch) == 1
    assert "`tablero` desaparece" in capsys.readouterr().out


def test_un_archivo_no_ascii_que_no_cambia_no_desaparece(bundle, monkeypatch, capsys):
    """Del lado del cambio se lista con `ls-files`: sin `-z`, el archivo «desaparecía»."""
    bundle.escribir("resources/tablero_práctica.yml", DASHBOARD_TOP)
    bundle.commit("agregar")
    bundle.escribir("README.md", "otra cosa\n")
    bundle.commit("cambio inocuo")
    assert correr(bundle, monkeypatch=monkeypatch) == 0
    assert "desaparece" not in capsys.readouterr().out


@pytest.mark.parametrize(
    "contenido",
    [
        "- una lista en el nivel superior\n",
        "variables:\n  - x\n",
        "targets:\n  - dev\n",
    ],
)
def test_un_documento_o_seccion_que_no_es_mapeo_falla_con_codigo_2(
    bundle, monkeypatch, capsys, contenido
):
    bundle.escribir("resources/d.yml", contenido)
    bundle.commit("forma inválida")
    assert correr(bundle, monkeypatch=monkeypatch) == 2
    assert "resources/d.yml" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("antes", "despues"),
    [
        # Renombrar un volumen se hace en sitio (UpdateWithID), no recrea.
        (
            "resources:\n  volumes:\n    v:\n      catalog_name: c\n      schema_name: s\n"
            "      name: forecast\n",
            "resources:\n  volumes:\n    v:\n      catalog_name: c\n      schema_name: s\n"
            "      name: forecast_v2\n",
        ),
        # Un override de variable escrito como `{default: x}` es el mismo valor.
        (
            "variables:\n  c:\n    default: mf\ntargets:\n  dev:\n    variables:\n      c: mf\n"
            "resources:\n  pipelines:\n    p:\n      catalog: ${var.c}\n",
            "variables:\n  c:\n    default: mf\ntargets:\n  dev:\n    variables:\n"
            "      c:\n        default: mf\n"
            "resources:\n  pipelines:\n    p:\n      catalog: ${var.c}\n",
        ),
        # Una variable con un bool conserva el tipo.
        (
            "variables:\n  sl:\n    default: true\n"
            "resources:\n  pipelines:\n    p:\n      serverless: true\n",
            "variables:\n  sl:\n    default: true\n"
            "resources:\n  pipelines:\n    p:\n      serverless: ${var.sl}\n",
        ),
        # `${bundle.target}` es el nombre del target.
        (
            "targets:\n  dev:\n    resources:\n      pipelines:\n        p:\n"
            "          catalog: mf_dev\n",
            "targets:\n  dev:\n    resources:\n      pipelines:\n        p:\n"
            "          catalog: mf_${bundle.target}\n",
        ),
        # Una ubicación con `/` final es la misma.
        (
            "resources:\n  schemas:\n    s:\n      name: s\n      catalog_name: c\n"
            "      storage_root: s3://b/r\n",
            "resources:\n  schemas:\n    s:\n      name: s\n      catalog_name: c\n"
            "      storage_root: s3://b/r/\n",
        ),
    ],
    ids=["volumen", "override-con-default", "bool-por-variable", "bundle-target", "barra"],
)
def test_lo_que_no_recrea_no_se_reporta(repo, monkeypatch, capsys, antes, despues):
    repo.escribir("databricks.yml", "bundle:\n  name: demo\n" + antes)
    repo.commit("antes")
    repo.escribir("databricks.yml", "bundle:\n  name: demo\n" + despues)
    repo.commit("después")
    assert correr(repo, monkeypatch=monkeypatch) == 0
    assert "RECREAR" not in capsys.readouterr().out


def test_un_ciclo_de_variables_no_agota_la_memoria(repo, monkeypatch, capsys):
    """Un ciclo no impide comparar lo demás. Con 4 referencias, sin tope, son ~8 MB: la prueba
    acotada del tope es `test_el_tope_acota_un_ciclo_de_variables`."""
    plantilla = (
        'bundle:\n  name: demo\nvariables:\n  a:\n    default: "' + "${var.a}" * 4 + '"\n'
        "resources:\n  pipelines:\n    p:\n      catalog: ${var.a}\n      schema: {schema}\n"
    )
    repo.escribir("databricks.yml", plantilla.replace("{schema}", "s"))
    repo.commit("antes")
    repo.escribir("databricks.yml", plantilla.replace("{schema}", "s2"))
    repo.commit("después")
    assert correr(repo, monkeypatch=monkeypatch) == 1
    assert "cambia `schema`" in capsys.readouterr().out


# --------------------------------------------------------------------------------------------
# Tercera revisión independiente del 04/12/2026: la ronda anterior abrió falsos negativos al
# quitar falsos positivos, y leía las clases del glob distinto que Go.
# --------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("antes", "despues"),
    [
        # Override abreviado de una variable compleja: el CLI lo lee como `default:` y lo
        # reemplaza entero.
        (
            "variables:\n  cfg:\n    type: complex\n    default:\n      catalog: a\n"
            "targets:\n  dev:\n    variables:\n      cfg:\n        catalog: b\n"
            "resources:\n  pipelines:\n    p:\n      catalog: ${var.cfg.catalog}\n",
            "variables:\n  cfg:\n    type: complex\n    default:\n      catalog: a\n"
            "targets:\n  dev:\n    variables:\n      cfg:\n        catalog: c\n"
            "resources:\n  pipelines:\n    p:\n      catalog: ${var.cfg.catalog}\n",
        ),
        # La `/` final del `storage` de un pipeline NO se normaliza: recrea.
        (
            "resources:\n  pipelines:\n    p:\n      storage: dbfs:/pipelines/x/\n",
            "resources:\n  pipelines:\n    p:\n      storage: dbfs:/pipelines/x\n",
        ),
        # Un valor largo que cambia se compara resuelto.
        (
            'variables:\n  l:\n    default: "' + "a" * 10_001 + '"\n'
            "resources:\n  pipelines:\n    p:\n      catalog: ${var.l}\n",
            'variables:\n  l:\n    default: "' + "b" * 10_001 + '"\n'
            "resources:\n  pipelines:\n    p:\n      catalog: ${var.l}\n",
        ),
    ],
    ids=["override-complejo-abreviado", "storage-con-barra", "valor-largo"],
)
def test_lo_que_si_recrea_se_sigue_reportando(repo, monkeypatch, capsys, antes, despues):
    repo.escribir("databricks.yml", "bundle:\n  name: demo\n" + antes)
    repo.commit("antes")
    repo.escribir("databricks.yml", "bundle:\n  name: demo\n" + despues)
    repo.commit("después")
    assert correr(repo, monkeypatch=monkeypatch) == 1
    assert "RECREAR" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("patron", "archivo", "lo_lee"),
    [
        # Dentro de una clase, `\-` es un guion literal y no forma rango (visto con el CLI 1.11).
        (r"resources/[a\-z].yml", "resources/-.yml", True),
        (r"resources/[a\-z].yml", "resources/m.yml", False),
        (r"resources/[a\]b].yml", "resources/].yml", True),
        # Fuera de una clase, `\d` es una `d`.
        (r"resources/\d.yml", "resources/d.yml", True),
        # Una clase nunca casa con `/`: el glob de Go compara carpeta por carpeta.
        ("resources[^x]d.yml", "resources/d.yml", False),
        ("resources[.-0]d.yml", "resources/d.yml", False),
    ],
)
def test_las_clases_y_escapes_del_glob_se_leen_como_en_go(
    repo, monkeypatch, capsys, patron, archivo, lo_lee
):
    repo.escribir("databricks.yml", f"bundle:\n  name: demo\ninclude:\n  - '{patron}'\n")
    repo.commit("include")
    _quitar(repo, archivo)
    assert correr(repo, monkeypatch=monkeypatch) == (1 if lo_lee else 0)
    assert ("`tablero` desaparece" in capsys.readouterr().out) is lo_lee


@pytest.mark.parametrize(
    "patron", ["resources/[a.yml", "resources/[]a].yml", "resources/[a-].yml", "x\\"]
)
def test_un_glob_que_go_rechaza_falla_con_codigo_2(repo, monkeypatch, capsys, patron):
    """El CLI sale con «syntax error in pattern»; aquí salía un traceback o se leía otra cosa."""
    repo.escribir("databricks.yml", f"bundle:\n  name: demo\ninclude:\n  - '{patron}'\n")
    repo.commit("include inválido")
    assert correr(repo, monkeypatch=monkeypatch) == 2
    assert "no es un glob válido" in capsys.readouterr().err


def test_dos_raices_de_bundle_fallan_con_codigo_2(repo, monkeypatch, capsys):
    """El CLI falla con «multiple bundle root configuration files found»."""
    repo.escribir("databricks.yml", "bundle:\n  name: demo\n")
    repo.escribir("bundle.yml", "bundle:\n  name: demo\n")
    repo.commit("dos raíces")
    assert correr(repo, monkeypatch=monkeypatch) == 2
    assert "dos raíces" in capsys.readouterr().err


# --------------------------------------------------------------------------------------------
# Cuarta revisión independiente del 04/12/2026. Cada caso que deja de marcarse lleva al lado el
# parecido que sí se sigue marcando (aprendizaje #81).
# --------------------------------------------------------------------------------------------

COMPLEJA = "variables:\n  cfg:\n    type: complex\n    default:\n      catalog: a\n"


@pytest.mark.parametrize(
    ("antes", "despues", "recrea"),
    [
        # Un override vacío conserva el default: si el default cambia, el catálogo cambia.
        (
            "variables:\n  n:\n    default: n0\ntargets:\n  dev:\n    variables:\n      n:\n"
            "resources:\n  pipelines:\n    p:\n      catalog: ${var.n}\n",
            "variables:\n  n:\n    default: n1\ntargets:\n  dev:\n    variables:\n      n:\n"
            "resources:\n  pipelines:\n    p:\n      catalog: ${var.n}\n",
            True,
        ),
        # Un dict con `default` y otras claves es el valor entero de la variable compleja.
        (
            COMPLEJA + "targets:\n  dev:\n    variables:\n      cfg:\n        default: foo\n"
            "        catalog: b\n"
            "resources:\n  pipelines:\n    p:\n      catalog: ${var.cfg.catalog}\n",
            COMPLEJA + "targets:\n  dev:\n    variables:\n      cfg:\n        default: foo\n"
            "        catalog: c\n"
            "resources:\n  pipelines:\n    p:\n      catalog: ${var.cfg.catalog}\n",
            True,
        ),
        # Su gemela: `{default: x, description: y}` es la forma larga, y su `default` es el valor.
        (
            "variables:\n  c:\n    default: a\ntargets:\n  dev:\n    variables:\n      c:\n"
            "        default: mf\n        description: d\n"
            "resources:\n  pipelines:\n    p:\n      catalog: ${var.c}\n",
            "variables:\n  c:\n    default: a\ntargets:\n  dev:\n    variables:\n      c:\n"
            "        default: mf2\n        description: d\n"
            "resources:\n  pipelines:\n    p:\n      catalog: ${var.c}\n",
            True,
        ),
        # Sólo una `/` final se normaliza: `x//` contra `x` se sigue marcando.
        (
            "resources:\n  volumes:\n    v:\n      name: v\n      storage_location: s3://b/x//\n",
            "resources:\n  volumes:\n    v:\n      name: v\n      storage_location: s3://b/x\n",
            True,
        ),
    ],
    ids=["override-vacio", "compleja-con-default", "forma-larga", "doble-barra"],
)
def test_overrides_y_ubicaciones_como_los_lee_el_cli(
    repo, monkeypatch, capsys, antes, despues, recrea
):
    repo.escribir("databricks.yml", "bundle:\n  name: demo\n" + antes)
    repo.commit("antes")
    repo.escribir("databricks.yml", "bundle:\n  name: demo\n" + despues)
    repo.commit("después")
    assert correr(repo, monkeypatch=monkeypatch) == (1 if recrea else 0)
    assert ("RECREAR" in capsys.readouterr().out) is recrea


@pytest.mark.parametrize(
    ("patron", "lo_lee"),
    [
        ("resources/[z-a].yml", False),
        ("resources/[z-ad].yml", True),
        # Negada y vacía: casa con cualquier carácter salvo `/`.
        ("resources/[^z-a].yml", True),
        ("resources[^z-a]d.yml", False),
    ],
)
def test_un_rango_invertido_no_casa_con_nada_y_no_truena(repo, monkeypatch, capsys, patron, lo_lee):
    """Go acepta `[z-a]` y no casa con nada; antes, aquí, `re.error`."""
    repo.escribir("databricks.yml", f"bundle:\n  name: demo\ninclude:\n  - '{patron}'\n")
    repo.commit("include")
    _quitar(repo, "resources/d.yml")
    assert correr(repo, monkeypatch=monkeypatch) == (1 if lo_lee else 0)
    assert ("`tablero` desaparece" in capsys.readouterr().out) is lo_lee


def test_quitar_la_raiz_sobrante_no_se_bloquea(repo, monkeypatch, capsys):
    """Dos raíces en la base: el PR que quita una no puede salir con código 2."""
    repo.escribir("databricks.yml", "bundle:\n  name: demo\n")
    repo.escribir("bundle.yml", "bundle:\n  name: demo\n")
    repo.commit("dos raíces")
    repo.borrar("bundle.yml")
    repo.commit("quitar la sobrante")
    assert correr(repo, monkeypatch=monkeypatch) == 0


def test_el_tope_acota_un_ciclo_de_variables():
    """Sin tope, cuatro referencias por vuelta llegan a ~8 MB en diez vueltas."""
    from lakehouse_tooling.check_destructive import _TOPE_DE_TEXTO, _Despliegue, _resolver

    despliegue = _Despliegue(recursos={}, variables={"a": "${var.a}" * 4}, bundle={})
    assert len(_resolver("${var.a}", despliegue)) <= 4 * _TOPE_DE_TEXTO


def test_un_valor_enorme_no_infla_el_reporte(repo, monkeypatch, capsys):
    """El resumen de un job de GitHub acepta hasta 1 MiB."""
    plantilla = "bundle:\n  name: demo\nresources:\n  pipelines:\n    p:\n      catalog: VALOR\n"
    repo.escribir("databricks.yml", plantilla.replace("VALOR", "a" * 200_000))
    repo.commit("antes")
    repo.escribir("databricks.yml", plantilla.replace("VALOR", "a" * 199_999 + "b"))
    repo.commit("después")
    assert correr(repo, monkeypatch=monkeypatch) == 1
    salida = capsys.readouterr().out
    assert len(salida) < 20_000
    # Se ven iguales al acortarlos, y el reporte dice que no lo son.
    assert "difieren después de lo que se muestra" in salida


def test_con_dos_raices_en_la_base_se_compara_contra_las_dos(repo, monkeypatch, capsys):
    """No se sabe con cuál se desplegó la última vez: basta con que una difiera."""
    repo.escribir("databricks.yml", "bundle:\n  name: t\nresources:\n  pipelines:\n    p: {}\n")
    repo.escribir(
        "bundle.yml", "bundle:\n  name: t\nresources:\n  pipelines:\n    p: {}\n    q: {}\n"
    )
    repo.commit("dos raíces")
    repo.borrar("bundle.yml")
    repo.commit("quitar una")
    assert correr(repo, monkeypatch=monkeypatch) == 1
    assert "`q` desaparece" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("override_antes", "override_despues", "default_despues", "recrea"),
    [
        # `{default: null}` conserva el default: si el default cambia, el catálogo cambia.
        ("{default: null}", "{default: null}", "n1", True),
        # Su gemela: pasar de `n:` a `{default: null}` no cambia nada.
        ("", "{default: null}", "n0", False),
        # `{lookup: null}` también conserva el default.
        ("{lookup: null}", "{lookup: null}", "n1", True),
        # Con `default` y `lookup` a la vez, el CLI toma el dict entero como valor: no se
        # resuelve, y no es el default.
        ("{default: null, lookup: null}", "{default: null, lookup: null}", "n1", False),
    ],
    ids=["default-null", "vacio-a-default-null", "lookup-null", "default-y-lookup"],
)
def test_un_override_con_default_null_conserva_el_default(
    repo, monkeypatch, capsys, override_antes, override_despues, default_despues, recrea
):
    plantilla = (
        "bundle:\n  name: demo\nvariables:\n  n:\n    default: DEFAULT\n"
        "targets:\n  dev:\n    variables:\n      n: OVERRIDE\n"
        "resources:\n  pipelines:\n    p:\n      catalog: ${var.n}\n"
    )
    repo.escribir(
        "databricks.yml", plantilla.replace("DEFAULT", "n0").replace("OVERRIDE", override_antes)
    )
    repo.commit("antes")
    repo.escribir(
        "databricks.yml",
        plantilla.replace("DEFAULT", default_despues).replace("OVERRIDE", override_despues),
    )
    repo.commit("después")
    assert correr(repo, monkeypatch=monkeypatch) == (1 if recrea else 0)
    assert ("RECREAR" in capsys.readouterr().out) is recrea


# --------------------------------------------------------------------------------------------
# Sexta revisión independiente del 04/12/2026.
# --------------------------------------------------------------------------------------------


@pytest.mark.parametrize("raiz_con_q", ["databricks.yml", "bundle.yml"])
def test_con_dos_raices_en_la_base_cualquiera_puede_tener_lo_que_desaparece(
    repo, monkeypatch, capsys, raiz_con_q
):
    """Espejo: lo que desaparece puede estar en la primera raíz o en la segunda."""
    con_q = "bundle:\n  name: t\nresources:\n  pipelines:\n    p: {}\n    q: {}\n"
    sin_q = "bundle:\n  name: t\nresources:\n  pipelines:\n    p: {}\n"
    otra = "bundle.yml" if raiz_con_q == "databricks.yml" else "databricks.yml"
    repo.escribir(raiz_con_q, con_q)
    repo.escribir(otra, sin_q)
    repo.commit("dos raíces")
    repo.escribir(otra, sin_q)
    repo.borrar(raiz_con_q)
    repo.commit("queda la otra")
    assert correr(repo, monkeypatch=monkeypatch) == 1
    assert "`q` desaparece" in capsys.readouterr().out


def test_lo_que_desaparece_de_las_dos_raices_se_reporta_una_vez(repo, monkeypatch, capsys):
    raiz = (
        "bundle:\n  name: t\ntargets:\n  dev: {}\nresources:\n  pipelines:\n    p: {}\n    q: {}\n"
    )
    repo.escribir("databricks.yml", raiz)
    repo.escribir("bundle.yml", raiz)
    repo.commit("dos raíces iguales")
    repo.escribir("databricks.yml", raiz.replace("    q: {}\n", ""))
    repo.borrar("bundle.yml")
    repo.commit("quitar q y la raíz sobrante")
    assert correr(repo, monkeypatch=monkeypatch) == 1
    salida = capsys.readouterr().out
    assert salida.count("`q` desaparece") == 1
    assert "dev, dev" not in salida


@pytest.mark.parametrize(
    "sobrante", ["a: [\n", "include:\n  - 'r/[a'\n", "targets:\n  - dev\n", "- x\n"]
)
def test_una_raiz_sobrante_rota_en_la_base_no_bloquea_el_pr_que_la_quita(
    repo, monkeypatch, capsys, sobrante
):
    """El CLI no puede leerla, así que nunca se desplegó: se compara contra la otra."""
    raiz = "bundle:\n  name: t\nresources:\n  pipelines:\n    p: {}\n    q: {}\n"
    repo.escribir("databricks.yml", raiz)
    repo.escribir("bundle.yml", sobrante)
    repo.commit("raíz sobrante rota")
    repo.escribir("databricks.yml", raiz.replace("    q: {}\n", ""))
    repo.borrar("bundle.yml")
    repo.commit("quitar la sobrante y q")
    # Gemela en la misma prueba: lo que desaparece de la raíz legible se sigue viendo.
    assert correr(repo, monkeypatch=monkeypatch) == 1
    assert "`q` desaparece" in capsys.readouterr().out


def test_un_campo_con_dict_o_lista_se_compara_sin_tronar(repo, monkeypatch, capsys):
    plantilla = "bundle:\n  name: t\nresources:\n  pipelines:\n    p:\n      catalog: VALOR\n"
    repo.escribir("databricks.yml", plantilla.replace("VALOR", "{x: 1}"))
    repo.commit("antes")
    repo.escribir("databricks.yml", plantilla.replace("VALOR", "[b]"))
    repo.commit("después")
    assert correr(repo, monkeypatch=monkeypatch) == 1
    assert "cambia `catalog`" in capsys.readouterr().out


def test_la_nota_de_valores_acortados_no_sale_sin_acortar(repo, monkeypatch, capsys):
    """`1` contra `'1'` se imprimen igual sin acortarse: no hay nada que esté oculto."""
    plantilla = "bundle:\n  name: t\nresources:\n  pipelines:\n    p:\n      catalog: VALOR\n"
    repo.escribir("databricks.yml", plantilla.replace("VALOR", "1"))
    repo.commit("antes")
    repo.escribir("databricks.yml", plantilla.replace("VALOR", "'1'"))
    repo.commit("después")
    assert correr(repo, monkeypatch=monkeypatch) == 1
    assert "difieren después" not in capsys.readouterr().out
