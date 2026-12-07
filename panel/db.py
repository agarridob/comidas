"""Estado propio del panel en SQLite: lo que no es de Mealie ni de HA.

Mealie sigue siendo la fuente de verdad de recetas, plan aprobado y valoraciones;
HA, de la lista de la compra. Aquí solo vive el estado del panel:

- borrador:      platos propuestos y aún no aprobados (aprobar = crearlos en Mealie).
                 `congelador = 1`: es una ración que sale del congelador.
- descongelado:  comidas cuyo congelado ya está en el frigo, por (fecha, tipo).
- compra_hecha:  platos cuyos ingredientes ya se pasaron a la lista de la compra.
- congelador:    inventario: raciones congeladas por receta.
- del_congelador: platos del plan aprobado que son una ración del congelador.
- procesado:     platos ya pasados por el inventario (para no contarlos dos veces).
- hueco_libre:   huecos quitados a mano (festivo, se come fuera…): el borrador no los
                 rellena.
- congelado:     inventario: ingredientes sueltos congelados ("Lubina (1 filete)").
- reserva_congelado: lo de `congelado` apartado para un plato aprobado al preparar la
                 compra (no se compra; la víspera, aviso de pasarlo al frigo). Al pasar
                 el día, se descuenta del inventario.
- nevera:        ingredientes frescos con fecha de "usar antes de" ("alitas · hasta el
                 miércoles"). El borrador les busca un hueco a tiempo; salen al pasar
                 el día del plato que los usa, o solos al caducar.

El fichero está en /var/lib/comidas (StateDirectory de systemd); conviene que entre
en el backup del servidor.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import sqlite3
from contextlib import closing, contextmanager
from fractions import Fraction
from pathlib import Path
from typing import Iterator

_ESQUEMA = """
CREATE TABLE IF NOT EXISTS borrador (
    id        INTEGER PRIMARY KEY,
    fecha     TEXT NOT NULL,           -- ISO, YYYY-MM-DD
    tipo      TEXT NOT NULL,           -- lunch | dinner
    receta_id TEXT NOT NULL,
    creado    TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS borrador_fecha ON borrador (fecha, tipo);

-- Platos del plan cuyos ingredientes ya se pasaron a la lista de la compra.
CREATE TABLE IF NOT EXISTS compra_hecha (
    fecha     TEXT NOT NULL,
    tipo      TEXT NOT NULL,
    receta_id TEXT NOT NULL,
    hecho     TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (fecha, tipo, receta_id)
);

-- Inventario del congelador: raciones por receta.
CREATE TABLE IF NOT EXISTS congelador (
    receta_id   TEXT PRIMARY KEY,
    raciones    INTEGER NOT NULL,
    actualizado TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Platos aprobados (en Mealie) que son una ración del congelador, no algo que cocinar.
CREATE TABLE IF NOT EXISTS del_congelador (
    fecha     TEXT NOT NULL,
    tipo      TEXT NOT NULL,
    receta_id TEXT NOT NULL,
    PRIMARY KEY (fecha, tipo)
);

-- Platos del plan que ya pasaron y se aplicaron al inventario (cocinado → entra,
-- del congelador → sale). Evita contarlos dos veces.
CREATE TABLE IF NOT EXISTS procesado (
    fecha     TEXT NOT NULL,
    tipo      TEXT NOT NULL,
    receta_id TEXT NOT NULL,
    PRIMARY KEY (fecha, tipo, receta_id)
);

-- Huecos (fecha, tipo) quitados a mano: el borrador no los rellena, ni al regenerar.
CREATE TABLE IF NOT EXISTS hueco_libre (
    fecha  TEXT NOT NULL,
    tipo   TEXT NOT NULL,
    PRIMARY KEY (fecha, tipo)
);

-- Ingredientes sueltos congelados, por clave normalizada (ingredientes.clave) y unidad
-- ('' = piezas). cantidad es una fracción en texto ("1", "1/2"); NULL = sin cantidad
-- (una bolsa de guisantes): cubre cualquier receta y no se gasta sola.
CREATE TABLE IF NOT EXISTS congelado (
    clave       TEXT NOT NULL,
    unidad      TEXT NOT NULL DEFAULT '',
    nombre      TEXT NOT NULL,
    cantidad    TEXT,
    actualizado TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (clave, unidad)
);

-- Lo de `congelado` apartado para un plato aprobado (fecha, tipo, receta).
CREATE TABLE IF NOT EXISTS reserva_congelado (
    fecha     TEXT NOT NULL,
    tipo      TEXT NOT NULL,
    receta_id TEXT NOT NULL,
    clave     TEXT NOT NULL,
    unidad    TEXT NOT NULL DEFAULT '',
    cantidad  TEXT,
    PRIMARY KEY (fecha, tipo, clave, unidad)
);

-- Ingredientes frescos de la nevera, por clave normalizada (ingredientes.clave).
-- hasta: último día en que se pueden comer (ISO). desde: día en que se apuntó; los
-- platos anteriores no lo gastan.
CREATE TABLE IF NOT EXISTS nevera (
    clave   TEXT PRIMARY KEY,
    nombre  TEXT NOT NULL,
    hasta   TEXT NOT NULL,
    desde   TEXT NOT NULL
);

-- Caché de los ingredientes de cada receta (claves normalizadas, en JSON), para
-- buscar lo de la nevera sin pedir a Mealie todas las recetas completas cada vez.
-- marca: el updatedAt de Mealie; si cambia, se vuelve a pedir.
CREATE TABLE IF NOT EXISTS claves_receta (
    receta_id TEXT PRIMARY KEY,
    marca     TEXT NOT NULL,
    claves    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS descongelado (
    fecha  TEXT NOT NULL,
    tipo   TEXT NOT NULL,
    hecho  TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (fecha, tipo)
);
"""


def ruta() -> Path:
    return Path(os.environ.get("COMIDAS_DB", "/var/lib/comidas/comidas.db"))


@contextmanager
def conexion(path: Path | str | None = None) -> Iterator[sqlite3.Connection]:
    """Conexión con el esquema creado y transacción: commit al salir, rollback si falla."""
    path = Path(path or ruta())
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as c:
        c.row_factory = sqlite3.Row
        c.executescript(_ESQUEMA)
        _migra(c)
        with c:
            yield c


def _migra(c: sqlite3.Connection) -> None:
    """Columnas añadidas después de crear la base de datos en producción."""
    columnas = {f["name"] for f in c.execute("PRAGMA table_info(borrador)")}
    if "congelador" not in columnas:
        c.execute("ALTER TABLE borrador ADD COLUMN congelador INTEGER NOT NULL DEFAULT 0")
        c.commit()


# --- Borrador --------------------------------------------------------------------

def borrador(c: sqlite3.Connection, desde: dt.date, hasta: dt.date) -> list[dict]:
    filas = c.execute(
        "SELECT id, fecha, tipo, receta_id, congelador FROM borrador WHERE fecha BETWEEN ? AND ? ORDER BY fecha, tipo",
        (desde.isoformat(), hasta.isoformat()),
    )
    return [dict(f) for f in filas]


def borrador_uno(c: sqlite3.Connection, id_: int) -> dict | None:
    f = c.execute("SELECT id, fecha, tipo, receta_id, congelador FROM borrador WHERE id = ?", (id_,)).fetchone()
    return dict(f) if f else None


def mete_borrador(c: sqlite3.Connection, fecha: dt.date, tipo: str, receta_id: str, congelador: bool = False) -> dict:
    cur = c.execute("INSERT INTO borrador (fecha, tipo, receta_id, congelador) VALUES (?, ?, ?, ?)",
                    (fecha.isoformat(), tipo, receta_id, int(congelador)))
    return {"id": cur.lastrowid, "fecha": fecha.isoformat(), "tipo": tipo, "receta_id": receta_id,
            "congelador": int(congelador)}


def cambia_borrador(c: sqlite3.Connection, id_: int, receta_id: str) -> None:
    """Otra receta para ese hueco: deja de ser una ración del congelador."""
    c.execute("UPDATE borrador SET receta_id = ?, congelador = 0 WHERE id = ?", (receta_id, id_))


def cocina_borrador(c: sqlite3.Connection, id_: int) -> None:
    """La misma receta, pero cocinada: deja de ser una ración del congelador."""
    c.execute("UPDATE borrador SET congelador = 0 WHERE id = ?", (id_,))


def borra_borrador(c: sqlite3.Connection, desde: dt.date, hasta: dt.date | None = None) -> int:
    hasta = hasta or dt.date.max
    return c.execute("DELETE FROM borrador WHERE fecha BETWEEN ? AND ?",
                     (desde.isoformat(), hasta.isoformat())).rowcount


def borra_borrador_id(c: sqlite3.Connection, id_: int) -> None:
    c.execute("DELETE FROM borrador WHERE id = ?", (id_,))


# --- Huecos libres -----------------------------------------------------------------

def huecos_libres(c: sqlite3.Connection, desde: dt.date, hasta: dt.date) -> set[tuple[str, str]]:
    filas = c.execute("SELECT fecha, tipo FROM hueco_libre WHERE fecha BETWEEN ? AND ?",
                      (desde.isoformat(), hasta.isoformat()))
    return {(f["fecha"], f["tipo"]) for f in filas}


def marca_libre(c: sqlite3.Connection, fecha: str, tipo: str, libre: bool) -> None:
    if libre:
        c.execute("INSERT OR IGNORE INTO hueco_libre (fecha, tipo) VALUES (?, ?)", (fecha, tipo))
    else:
        c.execute("DELETE FROM hueco_libre WHERE fecha = ? AND tipo = ?", (fecha, tipo))


# --- Descongelado -----------------------------------------------------------------

def descongelados(c: sqlite3.Connection, fecha: dt.date) -> set[str]:
    """Tipos (lunch/dinner) de esa fecha que ya están en el frigo."""
    return {f["tipo"] for f in c.execute("SELECT tipo FROM descongelado WHERE fecha = ?", (fecha.isoformat(),))}


def marca_descongelado(c: sqlite3.Connection, fecha: dt.date, tipo: str, hecho: bool) -> None:
    if hecho:
        c.execute("INSERT OR IGNORE INTO descongelado (fecha, tipo) VALUES (?, ?)", (fecha.isoformat(), tipo))
    else:
        c.execute("DELETE FROM descongelado WHERE fecha = ? AND tipo = ?", (fecha.isoformat(), tipo))


# --- Compra -----------------------------------------------------------------------

def compra_hecha(c: sqlite3.Connection, desde: dt.date, hasta: dt.date) -> set[tuple[str, str, str]]:
    filas = c.execute("SELECT fecha, tipo, receta_id FROM compra_hecha WHERE fecha BETWEEN ? AND ?",
                      (desde.isoformat(), hasta.isoformat()))
    return {(f["fecha"], f["tipo"], f["receta_id"]) for f in filas}


def marca_compra_hecha(c: sqlite3.Connection, platos: list[tuple[str, str, str]]) -> None:
    c.executemany("INSERT OR IGNORE INTO compra_hecha (fecha, tipo, receta_id) VALUES (?, ?, ?)", platos)


# --- Congelador -------------------------------------------------------------------

def congelador(c: sqlite3.Connection) -> dict[str, int]:
    """receta_id -> raciones (solo las que tienen alguna)."""
    return {f["receta_id"]: f["raciones"] for f in c.execute("SELECT receta_id, raciones FROM congelador WHERE raciones > 0")}


def suma_congelador(c: sqlite3.Connection, receta_id: str, delta: int) -> int:
    """Añade (o quita, con delta negativo) raciones. Nunca baja de 0. Devuelve las que quedan."""
    actual = (c.execute("SELECT raciones FROM congelador WHERE receta_id = ?", (receta_id,)).fetchone() or {"raciones": 0})["raciones"]
    nuevo = max(0, actual + delta)
    if nuevo:
        c.execute("INSERT INTO congelador (receta_id, raciones) VALUES (?, ?) "
                  "ON CONFLICT(receta_id) DO UPDATE SET raciones = excluded.raciones, actualizado = datetime('now')",
                  (receta_id, nuevo))
    else:
        c.execute("DELETE FROM congelador WHERE receta_id = ?", (receta_id,))
    return nuevo


def del_congelador(c: sqlite3.Connection, desde: dt.date, hasta: dt.date) -> set[tuple[str, str]]:
    """(fecha, tipo) de los platos aprobados que son una ración del congelador."""
    filas = c.execute("SELECT fecha, tipo FROM del_congelador WHERE fecha BETWEEN ? AND ?",
                      (desde.isoformat(), hasta.isoformat()))
    return {(f["fecha"], f["tipo"]) for f in filas}


def marca_del_congelador(c: sqlite3.Connection, fecha: str, tipo: str, receta_id: str) -> None:
    c.execute("INSERT OR REPLACE INTO del_congelador (fecha, tipo, receta_id) VALUES (?, ?, ?)", (fecha, tipo, receta_id))


def borra_del_congelador(c: sqlite3.Connection, fecha: str, tipo: str) -> None:
    c.execute("DELETE FROM del_congelador WHERE fecha = ? AND tipo = ?", (fecha, tipo))


# --- Ingredientes congelados ------------------------------------------------------

def _frac(texto: str | None) -> Fraction | None:
    return None if texto is None else Fraction(texto)


def congelados(c: sqlite3.Connection) -> list[dict]:
    """Inventario de ingredientes sueltos: clave, unidad (None = piezas), nombre y
    cantidad (Fraction, o None si no se lleva la cuenta)."""
    filas = c.execute("SELECT clave, unidad, nombre, cantidad FROM congelado ORDER BY clave, unidad")
    return [{"clave": f["clave"], "unidad": f["unidad"] or None, "nombre": f["nombre"],
             "cantidad": _frac(f["cantidad"])} for f in filas]


def mete_congelado(c: sqlite3.Connection, clave: str, unidad: str | None, nombre: str,
                   cantidad: Fraction | None) -> None:
    """Añade al inventario. Si ya había de lo mismo (clave y unidad), se suma; si una de
    las dos no tiene cantidad, el resultado tampoco."""
    f = c.execute("SELECT cantidad FROM congelado WHERE clave = ? AND unidad = ?", (clave, unidad or "")).fetchone()
    if f is not None:
        antes = _frac(f["cantidad"])
        cantidad = None if antes is None or cantidad is None else antes + cantidad
    c.execute("INSERT INTO congelado (clave, unidad, nombre, cantidad) VALUES (?, ?, ?, ?) "
              "ON CONFLICT(clave, unidad) DO UPDATE SET cantidad = excluded.cantidad, actualizado = datetime('now')",
              (clave, unidad or "", nombre, None if cantidad is None else str(cantidad)))


def suma_congelado(c: sqlite3.Connection, clave: str, unidad: str | None, delta: Fraction | None) -> Fraction | None:
    """Corrige la cantidad (delta negativo = sacar). Con delta None, o al llegar a 0, se
    quita del inventario (y sus reservas). Devuelve lo que queda (None = quitado o sin
    cantidad)."""
    f = c.execute("SELECT cantidad FROM congelado WHERE clave = ? AND unidad = ?", (clave, unidad or "")).fetchone()
    if f is None:
        return None
    antes = _frac(f["cantidad"])
    if delta is None or (antes is not None and antes + delta <= 0):
        c.execute("DELETE FROM congelado WHERE clave = ? AND unidad = ?", (clave, unidad or ""))
        c.execute("DELETE FROM reserva_congelado WHERE clave = ? AND unidad = ?", (clave, unidad or ""))
        return None
    if antes is None:
        return None
    c.execute("UPDATE congelado SET cantidad = ?, actualizado = datetime('now') WHERE clave = ? AND unidad = ?",
              (str(antes + delta), clave, unidad or ""))
    return antes + delta


def reservas(c: sqlite3.Connection, desde: dt.date | None = None, hasta: dt.date | None = None) -> list[dict]:
    """Lo apartado para platos entre esas fechas (por defecto, todo)."""
    filas = c.execute(
        "SELECT fecha, tipo, receta_id, clave, unidad, cantidad FROM reserva_congelado "
        "WHERE fecha BETWEEN ? AND ? ORDER BY fecha, tipo",
        ((desde or dt.date.min).isoformat(), (hasta or dt.date.max).isoformat()))
    return [{**dict(f), "unidad": f["unidad"] or None, "cantidad": _frac(f["cantidad"])} for f in filas]


def reserva(c: sqlite3.Connection, fecha: str, tipo: str, receta_id: str, clave: str, unidad: str | None,
            cantidad: Fraction | None) -> None:
    c.execute("INSERT OR REPLACE INTO reserva_congelado (fecha, tipo, receta_id, clave, unidad, cantidad) "
              "VALUES (?, ?, ?, ?, ?, ?)",
              (fecha, tipo, receta_id, clave, unidad or "", None if cantidad is None else str(cantidad)))


def borra_reservas(c: sqlite3.Connection, fecha: str, tipo: str) -> None:
    """El plato se quitó: lo apartado para él vuelve a estar libre."""
    c.execute("DELETE FROM reserva_congelado WHERE fecha = ? AND tipo = ?", (fecha, tipo))


def congelado_libre(c: sqlite3.Connection) -> list[dict]:
    """El inventario menos lo ya apartado para algún plato. Lo que no tiene cantidad
    sigue libre aunque esté apartado (una bolsa da para varias veces)."""
    apartado: dict[tuple[str, str | None], Fraction] = {}
    for r in reservas(c):
        if r["cantidad"] is not None:
            k = (r["clave"], r["unidad"])
            apartado[k] = apartado.get(k, Fraction(0)) + r["cantidad"]
    out = []
    for f in congelados(c):
        if f["cantidad"] is not None:
            f = {**f, "cantidad": f["cantidad"] - apartado.get((f["clave"], f["unidad"]), Fraction(0))}
            if f["cantidad"] <= 0:
                continue
        out.append(f)
    return out


def consume_reservas(c: sqlite3.Connection, hasta: dt.date) -> int:
    """Platos ya pasados: lo apartado para ellos sale del inventario. Devuelve cuántas
    reservas se aplicaron."""
    hechas = reservas(c, dt.date.min, hasta)
    for r in hechas:
        if r["cantidad"] is not None:
            suma_congelado(c, r["clave"], r["unidad"], -r["cantidad"])
    c.execute("DELETE FROM reserva_congelado WHERE fecha <= ?", (hasta.isoformat(),))
    return len(hechas)


# --- Nevera -----------------------------------------------------------------------

def nevera(c: sqlite3.Connection) -> list[dict]:
    """Lo apuntado en la nevera, de lo que caduca antes a lo que caduca después.
    hasta y desde como dt.date."""
    filas = c.execute("SELECT clave, nombre, hasta, desde FROM nevera ORDER BY hasta, clave")
    return [{"clave": f["clave"], "nombre": f["nombre"], "hasta": dt.date.fromisoformat(f["hasta"]),
             "desde": dt.date.fromisoformat(f["desde"])} for f in filas]


def mete_nevera(c: sqlite3.Connection, clave: str, nombre: str, hasta: dt.date, hoy: dt.date) -> None:
    """Apunta algo en la nevera. Si ya estaba (misma clave), se cambian nombre y fecha."""
    c.execute("INSERT INTO nevera (clave, nombre, hasta, desde) VALUES (?, ?, ?, ?) "
              "ON CONFLICT(clave) DO UPDATE SET nombre = excluded.nombre, hasta = excluded.hasta, "
              "desde = excluded.desde",
              (clave, nombre, hasta.isoformat(), hoy.isoformat()))


def saca_nevera(c: sqlite3.Connection, clave: str) -> bool:
    return c.execute("DELETE FROM nevera WHERE clave = ?", (clave,)).rowcount > 0


def caduca_nevera(c: sqlite3.Connection, hoy: dt.date) -> int:
    """Fuera lo que tenía que comerse antes de hoy."""
    return c.execute("DELETE FROM nevera WHERE hasta < ?", (hoy.isoformat(),)).rowcount


def claves_receta(c: sqlite3.Connection) -> dict[str, tuple[str, list[str]]]:
    """receta_id -> (marca, claves de sus ingredientes)."""
    return {f["receta_id"]: (f["marca"], json.loads(f["claves"]))
            for f in c.execute("SELECT receta_id, marca, claves FROM claves_receta")}


def guarda_claves(c: sqlite3.Connection, receta_id: str, marca: str, claves: list[str]) -> None:
    c.execute("INSERT OR REPLACE INTO claves_receta (receta_id, marca, claves) VALUES (?, ?, ?)",
              (receta_id, marca, json.dumps(claves, ensure_ascii=False)))


def procesados(c: sqlite3.Connection, desde: dt.date, hasta: dt.date) -> set[tuple[str, str, str]]:
    filas = c.execute("SELECT fecha, tipo, receta_id FROM procesado WHERE fecha BETWEEN ? AND ?",
                      (desde.isoformat(), hasta.isoformat()))
    return {(f["fecha"], f["tipo"], f["receta_id"]) for f in filas}


def marca_procesado(c: sqlite3.Connection, fecha: str, tipo: str, receta_id: str) -> None:
    c.execute("INSERT OR IGNORE INTO procesado (fecha, tipo, receta_id) VALUES (?, ?, ?)", (fecha, tipo, receta_id))


# --- Posponer -----------------------------------------------------------------------

def _desplaza_tabla(c: sqlite3.Connection, tabla: str, extra: tuple[str, ...], tipo: str, desde: dt.date, signo: str) -> None:
    """Corre `signo` las filas de `tabla` de ese tipo desde `desde`. Las tablas tienen
    clave con la fecha: se reescriben en bloque para no chocar a mitad del UPDATE."""
    cols = ", ".join(("fecha",) + extra)
    filas = c.execute(f"SELECT {cols} FROM {tabla} WHERE tipo = ? AND fecha >= ?", (tipo, desde.isoformat())).fetchall()
    c.execute(f"DELETE FROM {tabla} WHERE tipo = ? AND fecha >= ?", (tipo, desde.isoformat()))
    marcas = ", ".join(["date(?, ?)", "?"] + ["?"] * len(extra))
    c.executemany(f"INSERT OR IGNORE INTO {tabla} (fecha, tipo{''.join(', ' + e for e in extra)}) VALUES ({marcas})",
                  [(f["fecha"], signo, tipo, *(f[e] for e in extra)) for f in filas])


def desplaza(c: sqlite3.Connection, tipo: str, desde: dt.date, dias: int) -> None:
    """Al posponer, el borrador, lo descongelado, lo ya pasado a la compra, las
    raciones del congelador y lo apartado del congelador de ese tipo desde `desde` se
    corren igual que el plan de Mealie: el estado sigue al plato."""
    signo = f"{dias:+d} days"
    c.execute("UPDATE borrador SET fecha = date(fecha, ?) WHERE tipo = ? AND fecha >= ?",
              (signo, tipo, desde.isoformat()))
    _desplaza_tabla(c, "descongelado", (), tipo, desde, signo)
    _desplaza_tabla(c, "compra_hecha", ("receta_id",), tipo, desde, signo)
    _desplaza_tabla(c, "del_congelador", ("receta_id",), tipo, desde, signo)
    _desplaza_tabla(c, "reserva_congelado", ("receta_id", "clave", "unidad", "cantidad"), tipo, desde, signo)
