# Etendo quality report

Recolecta todos los días, desde Sonar (sonar1), la cobertura y el coeficiente de calidad (CQ) de:

- **Etendo Go**, **Schema Forge** y **Schema Forge Core**, en `main` y en `develop`.
- **Etendo Core** (`etendo-ai/etendo_core`), en `main` y en `develop`. Va en un grupo aparte porque es código heredado de mucho volumen y taparía a los demás.
- **Los módulos extra de Go**: los que lista `jenkinsExtraModules.txt` en `etendo-ai/com.etendoerp.go@main`, cada uno en la rama que fija `jenkinsExtraModulesBranches.txt`.

La clave de Sonar de cada repo sale de su `sonar-project.properties` (por la API de GitHub, sin clonar). Publica las métricas, el dashboard y los monitores «Etendo — Calidad de código (Sonar)» en Datadog.

Reemplaza a `koodu_software/sonar-coverage` (xlsx en Drive) para Go y Schema Forge.

## Coeficiente de calidad

Por módulo, de 0 a 100:

| Componente | Peso | Cálculo |
|---|---|---|
| Críticos | 30% | `1 / (1 + blockers×10 + críticos×5)` |
| Seguridad | 30% | `1 / (1 + hotspots×3)` |
| Cobertura | 20% | `cobertura / 100` |
| No críticos | 15% | `1 / (1 + (majors×2 + minors + infos×0.3) / kLOC)` |
| Duplicación | 5% | `max(0, 1 − duplicación% / 3)` |

El CQ del sistema es la media geométrica de los CQ de cada módulo, ponderada por kLOC. Se calcula para cuatro alcances (`scope`):
- `core`: Go, Schema Forge y Schema Forge Core en `main`.
- `etendo_core`: Etendo Core en `main`.
- `extra_modules`: los módulos extra de Go.
- `all`: los tres anteriores juntos.

La cobertura del sistema es la cobertura ponderada por líneas a cubrir.

## Métricas en Datadog

Todas llevan las etiquetas `product:etendo` y `source:sonar`.

- `etendo.quality.module.*`, con las etiquetas `module`, `group` (`core`, `etendo_core` o `extra_module`) y `branch`:
  - las métricas de Sonar: `coverage`, `lines_to_cover`, `ncloc`, `*_violations`, `security_hotspots`, `duplicated_lines_density`;
  - `cq` y sus componentes `cq_criticals`, `cq_security`, `cq_coverage`, `cq_non_critical` y `cq_duplication`;
  - código nuevo (el período que define Sonar para cada proyecto): `new_coverage`, `new_violations` y `new_lines_to_cover`;
  - `quality_gate_failed`: 1 si el quality gate está en rojo;
  - `analysis_age_days`: días desde el último análisis de la rama;
  - `unanalyzed_commit_days`: cuánto más nuevo que el último análisis es el último commit con código. Se calcula comparando en GitHub la revisión analizada con la rama e ignora los cambios que son solo de CI (`.github/`, `.githooks/`, `Jenkinsfile`, `jenkinsExtraModules*.txt`, `*.md`). Si la revisión analizada no existe en el repo, usa el último commit de la rama;
  - `analyzed`: 1 si el módulo tiene análisis en Sonar, 0 si no.
- `etendo.quality.system.{cq,coverage,ncloc,modules}`, con la etiqueta `scope`.
- `etendo.quality.unanalyzed_modules`, `etendo.quality.quality_gate_failed_modules` y `etendo.quality.stale_modules` (con código sin analizar hace más de 2 días).

## Monitores en Datadog

`--monitors` crea o actualiza seis monitores, todos con la etiqueta `managed-by:etendo-quality-report`. Cada uno avisa por módulo y rama, y los que comparan con el día anterior solo avisan cuando el número cambia, no mientras sigue mal:

- **[Calidad] Quality gate pasó a rojo**: estaba OK el día anterior.
- **[Calidad] Cobertura de un módulo bajó más de 2 puntos**: compara con el día anterior.
- **[Calidad] CQ de un módulo cayó más de 5 puntos**: compara con el día anterior.
- **[Calidad] Commits sin analizar en Sonar**: el último commit con código es más de 2 días más nuevo que el último análisis. Significa que el pipeline del módulo no analiza o que sube a otro Sonar.
- **[Calidad] El reporte de calidad dejó de publicar**: el job no publicó en 48 h o no midió ningún módulo.
- **[Calidad] No se pudieron enviar los avisos de issues nuevos**: falló `new_issues.py` (métrica `etendo.quality.alerts_failed`). Los issues sin avisar se reintentan en la corrida siguiente.

## Avisos de issues nuevos

`new_issues.py` compara issue por issue contra los que ya vio (guarda solo hashes, en la caché de Actions) y manda un evento a Datadog (API de eventos v2), dirigido a `DD_NOTIFY`, solo si entró algo:

- **cada día**: Blocker, Critical, bugs, vulnerabilidades y hotspots nuevos en develop (Go, Schema Forge, SF Core y Etendo Core) o en la rama de cada módulo extra;
- **los lunes**: los demás Major nuevos de la semana.

Cada issue trae el link a Sonar y el último PR que tocó el archivo. Es el PR probable: Sonar atribuye el issue a quien escribió la línea, que puede ser vieja. La primera corrida de cada proyecto solo toma la base y no avisa nada. Solo mira issues de los últimos 30 días.

No avisa los issues viejos que solo cambiaron de lugar: al renombrar o mover código, Sonar cierra el issue y abre otro igual. Se descarta un issue nuevo si en el mismo archivo se cerró hace poco otro con la misma regla y el mismo mensaje (3 días para el aviso diario, 8 para el semanal). Cada issue cerrado descarta uno solo, y si el mensaje cambió (por ejemplo, subió la complejidad) se avisa igual.

Como el reporte corre una vez por día, el aviso llega al día siguiente del análisis. Para enterarse en el momento de cada análisis, cada persona puede activar en Sonar (My Account → Notifications) los avisos de issues nuevos, hotspots nuevos y cambios del quality gate de sus proyectos.

`DD_NOTIFY` (por ejemplo `@slack-canal` o un mail) se agrega al mensaje de todos para que avisen a alguien.

## Uso

```sh
export SONAR_HOST_URL=https://sonar1.etendo.cloud SONAR_TOKEN=... GITHUB_TOKEN=...
python3 collect.py --dry-run --verbose        # recolecta e imprime todas las cifras, sin tocar Datadog
DD_API_KEY=... python3 collect.py             # envía las métricas
DD_API_KEY=... DD_APP_KEY=... python3 collect.py --dashboard --monitors   # y además el dashboard y los monitores
python3 new_issues.py --dry-run --verbose     # muestra los avisos, sin enviarlos ni guardar lo visto
python3 -m unittest -v test_collect test_new_issues
```

Solo usa la biblioteca estándar de Python (3.9 o superior). `DD_SITE` es `datadoghq.eu` por defecto.

## Ejecución

El workflow `.github/workflows/quality-report.yml` corre todos los días a las 04:00 UTC y también se puede lanzar a mano (con `dry_run` para no enviar nada). Usa los secretos de la organización etendo-ai:
- `SONAR_HOST_URL` y `SONAR_READ_TOKEN`: lectura de sonar1.
- `ETENDOBOT_TOKEN`: para leer de los repos privados de etendo-ai el `sonar-project.properties`, las listas de módulos extra de Go y los commits.
- `DD_API_KEY`: para enviar las métricas.
- `DD_APP_KEY` (opcional, con `dashboards_write` y `monitors_write`): si no está, se envían las métricas pero no se actualizan el dashboard ni los monitores.
- `DD_NOTIFY` (opcional): a quién avisan los monitores, por ejemplo `@slack-canal` o `@` y un mail. Es un secreto del repo y no una variable porque el log es público y mostraría el valor.
- `DD_NOTIFY_TEAM` (opcional): a qué dev y a qué PM avisar según quién hizo el PR probable, en JSON: `{"usuario-de-github": {"mail": "dev@ejemplo.com", "pm": "pm@ejemplo.com"}}` (`pm` se puede omitir). `DD_NOTIFY` recibe siempre todos los issues; además cada dev y su PM reciben solo los suyos, y el resumen semanal va al PM y no al dev. Si el PR es de un bot se usa quien escribió el commit, y si tampoco está en la lista solo avisa a `DD_NOTIFY`. También es un secreto, por lo mismo.

Variable opcional: `DD_SITE` (por defecto `datadoghq.eu`).

El repo es público para que le lleguen los secretos de la org (en el plan Free no llegan a los repos privados). Por eso el log del workflow muestra solo conteos y no se sube `report.json` como artefacto: las cifras por módulo quedan solo en Datadog. Para verlas en local, `python3 collect.py --dry-run --verbose`.
