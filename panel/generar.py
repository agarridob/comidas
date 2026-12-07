"""Generación del borrador semanal (sorteo ponderado por valoración).

El borrador vive en la base de datos del panel (panel/db.py), no en Mealie: el plan
de Mealie solo contiene lo aprobado. El panel muestra el borrador mezclado con el
plan; "Cambiar" sortea otra receta para un hueco y "Aprobar" crea las entradas en
Mealie y vacía el borrador. "Quitar" deja un hueco libre (festivo, se come fuera…),
del borrador o de lo aprobado, y el borrador ya no lo rellena.

Uso (en el servidor; lo lanza el timer del domingo):
    python -m panel.generar               # semana que empieza el próximo lunes
    python -m panel.generar --lunes 2026-10-05
    python -m panel.generar --avisar      # y avisa al móvil (lo usa el timer)
"""

from __future__ import annotations

import argparse
import datetime as dt
import os
import random
import sqlite3
from collections import Counter

import httpx

from . import avisos, config, db, ingredientes
from .mealie import Mealie


def _slugs(receta: dict) -> set[str]:
    return {t["slug"] for t in receta.get("tags") or []}


def peso(receta: dict) -> float:
    estrellas = receta.get("rating") or config.ESTRELLAS_SIN_VALORAR
    return float(estrellas) ** 2


def proximo_lunes(hoy: dt.date) -> dt.date:
    return hoy + dt.timedelta(days=7 - hoy.weekday())


def huecos(lunes: dt.date, desde: dt.date) -> list[tuple[dt.date, str]]:
    """(fecha, tipo) a planificar en la semana de `lunes`, sin días anteriores a `desde`."""
    out = []
    for dia, tipos in sorted(config.HUECOS.items()):
        fecha = lunes + dt.timedelta(days=dia)
        if fecha >= desde:
            out.extend((fecha, t) for t in tipos)
    return out


def _cabe(receta: dict, cuenta: Counter) -> bool:
    return all(cuenta[s] < config.MAXIMOS[s] for s in _slugs(receta) if s in config.MAXIMOS)


def _sortea(candidatas: list[dict], rng: random.Random, favoritas: set[str] = frozenset(),
            recientes: set[str] = frozenset()) -> dict | None:
    if not candidatas:
        return None
    pesos = [peso(r)
             * (config.PESO_CONGELADO if r["id"] in favoritas else 1)
             * (config.PESO_RECIENTE if r["id"] in recientes else 1)
             for r in candidatas]
    return rng.choices(candidatas, weights=pesos)[0]


def usa(nombre: str, clave: str) -> bool:
    """¿El nombre (de una receta o de un ingrediente) lleva esa clave, como palabras
    enteras? "Alitas de pollo al horno" lleva "alita" y "alita de pollo"."""
    return ingredientes.lleva(nombre, clave)


def usan_congelado(recetas: list[dict], claves: set[str]) -> set[str]:
    """Ids de las recetas cuyo nombre lleva algo del congelador ("Lubina al horno" con
    lubina congelada). Solo el nombre: el resumen de Mealie no trae ingredientes."""
    return {r["id"] for r in recetas if any(usa(r.get("name") or "", k) for k in claves)}


def sirve_para(receta: dict, tipo: str) -> bool:
    """¿La receta vale para ese hueco? Según su categoría de Mealie (comida / cena).
    Sin ninguna de las dos categorías, vale para cualquiera."""
    cats = {c["slug"] for c in receta.get("recipeCategory") or []} & set(config.CATEGORIA.values())
    return not cats or config.CATEGORIA[tipo] in cats


def elige(recetas: list[dict], tipos: list[str], fijas: list[dict], recientes: set[str],
          rng: random.Random, favoritas: set[str] = frozenset(),
          excluye: set[str] = frozenset()) -> list[dict | None]:
    """Elige una receta distinta para cada hueco de `tipos` (lunch/dinner), alineada
    con él, de modo que junto con `fijas` (ya en la semana) se cumplan mínimos y
    máximos. La categoría (comida/cena) nunca se relaja: antes queda el hueco a None.
    Primero se cubren los mínimos, luego se rellena; si faltan recetas, se relajan
    las reglas de variedad. Las `recientes` (planificadas hace poco) pesan menos en el
    sorteo y las `favoritas` (usan algo del congelador), más. Las de `excluye` no salen
    (la que se está cambiando con "Cambiar")."""
    usadas = {r["id"] for r in fijas} | set(excluye)
    cuenta = Counter(s for r in fijas for s in _slugs(r))
    out: list[dict | None] = [None] * len(tipos)

    def libres(tipo: str | None = None) -> list[int]:
        return [i for i, t in enumerate(tipos) if out[i] is None and (tipo is None or t == tipo)]

    def pool(tipo: str | None, *, etiqueta: str | None = None, con_reglas=True) -> list[dict]:
        return [
            r for r in recetas
            if r["id"] not in usadas
            and (tipo is None or sirve_para(r, tipo))
            and (etiqueta is None or etiqueta in _slugs(r))
            and (not con_reglas or _cabe(r, cuenta))
        ]

    def toma(r: dict, i: int) -> None:
        out[i] = r
        usadas.add(r["id"])
        cuenta.update(_slugs(r))

    # Mínimos: la receta puede ir a cualquier tipo con hueco libre que le sirva;
    # si le sirven los dos, al que tenga más huecos libres.
    tipos_libres = lambda: {tipos[i] for i in libres()}  # noqa: E731
    for etiqueta, minimo in config.MINIMOS.items():
        while cuenta[etiqueta] < minimo and libres():
            cands = [r for r in pool(None, etiqueta=etiqueta) if any(sirve_para(r, t) for t in tipos_libres())]
            r = _sortea(cands, rng, favoritas, recientes)
            if r is None:
                break
            tipo = max((t for t in tipos_libres() if sirve_para(r, t)), key=lambda t: len(libres(t)))
            toma(r, rng.choice(libres(tipo)))
    # Relleno, hueco a hueco en orden aleatorio.
    pendientes = libres()
    rng.shuffle(pendientes)
    for i in pendientes:
        t = tipos[i]
        r = (_sortea(pool(t), rng, favoritas, recientes)
             or _sortea(pool(t, con_reglas=False), rng, favoritas, recientes))
        if r is not None:   # si no, el hueco se queda libre
            toma(r, i)
    return out


# --- Congelador ------------------------------------------------------------------

def es_congelable(receta: dict | None) -> bool:
    return bool(receta) and config.ETIQUETA_CONGELABLE in _slugs(receta)


def raciones(receta: dict | None) -> int:
    return max(1, int((receta or {}).get("recipeServings") or 1))


def coloca_congelador(huecos_: list[tuple[dt.date, str]], disponibles: dict[str, int],
                      recetas: dict[str, dict], rng: random.Random) -> dict[int, dict]:
    """Reparte las raciones congeladas en los huecos (índice -> receta). Cada ración va a
    un hueco cuya categoría le sirva, procurando no repetir día con la misma receta.
    Lo que no cabe se queda en el congelador para la semana siguiente."""
    libres = set(range(len(huecos_)))
    out: dict[int, dict] = {}
    for rid, n in sorted(disponibles.items()):
        r = recetas.get(rid)
        if r is None:
            continue
        dias: set[dt.date] = set()
        for _ in range(n):
            cands = [i for i in libres if sirve_para(r, huecos_[i][1])]
            otro_dia = [i for i in cands if huecos_[i][0] not in dias]
            if not cands:
                break
            i = rng.choice(otro_dia or cands)
            out[i] = r
            libres.discard(i)
            dias.add(huecos_[i][0])
    return out


# --- Nevera ----------------------------------------------------------------------

Ingredientes = dict[str, frozenset[str]]   # receta_id -> claves de sus ingredientes


def lleva_receta(nombre: str, receta_id: str | None, clave: str, ings: Ingredientes) -> bool:
    """¿La receta lleva eso de la nevera? En el nombre ("Alitas de pollo…") o entre
    sus ingredientes ("Pesto" en el bocata capresse), como palabras enteras."""
    return usa(nombre, clave) or any(f" {clave} " in f" {k} " for k in ings.get(receta_id) or ())


def claves_ingredientes(m: Mealie, c: sqlite3.Connection, recetas: list[dict]) -> Ingredientes:
    """Claves de los ingredientes de esas recetas (resúmenes de Mealie). El resumen no
    trae ingredientes: se pide la receta completa, y se guarda en SQLite hasta que
    cambie su updatedAt. Una receta que no se puede leer se queda sin ingredientes."""
    cache = db.claves_receta(c)
    out: Ingredientes = {}
    for r in recetas:
        if not r or not r.get("id") or r["id"] in out:
            continue
        marca = r.get("updatedAt") or r.get("dateUpdated") or ""
        if r["id"] in cache and cache[r["id"]][0] == marca:
            out[r["id"]] = frozenset(cache[r["id"]][1])
            continue
        try:
            completa = m.receta(r["slug"])
        except httpx.HTTPError:
            continue
        claves = sorted({ingredientes.clave(l.nombre) for ing in completa.get("recipeIngredient") or []
                         for l in ingredientes.parsea_todas(ing)} - {""})
        db.guarda_claves(c, r["id"], marca, claves)
        out[r["id"]] = frozenset(claves)
    return out


def sin_plato(nevera: list[dict], platos: list[tuple[str, str, str | None]], ings: Ingredientes = {}) -> list[dict]:
    """Lo de la nevera que ningún plato usa a tiempo. `platos`: (fecha ISO, nombre,
    receta_id) de lo planificado desde hoy; un plato la usa si la lleva (nombre o
    ingredientes) y cae no más tarde de su fecha límite."""
    return [n for n in nevera
            if not any(f <= n["hasta"].isoformat() and lleva_receta(nombre, rid, n["clave"], ings)
                       for f, nombre, rid in platos)]


def coloca_nevera(huecos_: list[tuple[dt.date, str]], indices: list[int], pendientes: list[dict],
                  recetas: list[dict], fijas: list[dict], recientes: set[str],
                  rng: random.Random, ings: Ingredientes = {}) -> dict[int, dict]:
    """A cada cosa de la nevera sin plato, una receta que la lleve (en el nombre o entre
    sus ingredientes), en un hueco de `indices` que caiga a tiempo (el más temprano que
    le sirva). Primero lo que
    caduca antes. Se respetan las reglas de variedad con `fijas` si se puede; si no, se
    relajan: antes que tirar algo, repetir. Lo que no encuentra receta o hueco a tiempo
    se queda sin colocar (el panel avisa). Devuelve índice -> receta."""
    usadas = {r["id"] for r in fijas}
    cuenta = Counter(s for r in fijas for s in _slugs(r))
    libres = set(indices)
    out: dict[int, dict] = {}
    for n in sorted(pendientes, key=lambda n: n["hasta"]):
        # Una receta ya colocada puede llevar también esto (pollo con pimientos).
        if any(huecos_[i][0] <= n["hasta"] and lleva_receta(r.get("name") or "", r["id"], n["clave"], ings)
               for i, r in out.items()):
            continue
        a_tiempo = [i for i in libres if huecos_[i][0] <= n["hasta"]]
        cands = [r for r in recetas if r["id"] not in usadas
                 and lleva_receta(r.get("name") or "", r["id"], n["clave"], ings)
                 and any(sirve_para(r, huecos_[i][1]) for i in a_tiempo)]
        r = _sortea([r for r in cands if _cabe(r, cuenta)], rng, recientes=recientes) or \
            _sortea(cands, rng, recientes=recientes)
        if r is None:
            continue
        i = min((i for i in a_tiempo if sirve_para(r, huecos_[i][1])),
                key=lambda i: (huecos_[i][0], huecos_[i][1] != "lunch"))
        out[i] = r
        libres.discard(i)
        usadas.add(r["id"])
        cuenta.update(_slugs(r))
    return out


def nombre_entrada(e: dict) -> str:
    """Nombre de un plato de Mealie: el de la receta o, si es una nota suelta, su título."""
    return (e.get("recipe") or {}).get("name") or e.get("title") or ""


def _nevera_sin_plato(m: Mealie, c: sqlite3.Connection, hoy: dt.date, por_id: dict[str, dict],
                      ings: Ingredientes, *, sin_borrador: int | None = None,
                      extra: list[tuple[str, str, str | None]] = ()) -> list[dict]:
    """Lo de la nevera (sin caducar) que nada de lo planificado desde hoy usa a tiempo:
    ni lo aprobado en Mealie, ni el borrador (salvo la fila `sin_borrador`), ni `extra`."""
    items = [n for n in db.nevera(c) if n["hasta"] >= hoy]
    if not items:
        return []
    hasta = max(n["hasta"] for n in items)
    platos = [(e["date"], nombre_entrada(e), e.get("recipeId")) for e in m.plan(hoy, hasta)]
    platos += [(b["fecha"], (por_id.get(b["receta_id"]) or {}).get("name") or "", b["receta_id"])
               for b in db.borrador(c, hoy, hasta) if b["id"] != sin_borrador]
    return sin_plato(items, platos + list(extra), ings)


def _ings_si_nevera(m: Mealie, c: sqlite3.Connection, hoy: dt.date, recetas: list[dict]) -> Ingredientes:
    """Ingredientes de todas las recetas, solo si hay algo en la nevera (si no, no hacen falta)."""
    return claves_ingredientes(m, c, recetas) if any(n["hasta"] >= hoy for n in db.nevera(c)) else {}


# --- Contra Mealie y la base de datos del panel -------------------------------------

def _recientes(m: Mealie, lunes: dt.date) -> set[str]:
    desde = lunes - dt.timedelta(days=config.DIAS_RECIENTES)
    return {e["recipeId"] for e in m.plan(desde, lunes - dt.timedelta(days=1)) if e.get("recipeId")}


def _semana(lunes: dt.date) -> tuple[dt.date, dt.date]:
    return lunes, lunes + dt.timedelta(days=6)


def sincroniza(m: Mealie, c: sqlite3.Connection, hoy: dt.date) -> None:
    """Aplica al inventario los platos de los últimos 14 días que ya pasaron: un
    congelable cocinado mete (raciones - 1) al congelador; una ración del congelador
    comida, saca 1. Cada plato se procesa una sola vez. Los ingredientes congelados
    apartados para platos ya pasados también salen. De la nevera sale lo que usó un
    plato ya pasado (apuntado antes de ese día) y lo que caducó."""
    desde, hasta = hoy - dt.timedelta(days=14), hoy - dt.timedelta(days=1)
    db.consume_reservas(c, hasta)
    db.caduca_nevera(c, hoy)
    nevera = db.nevera(c)
    hechos = db.procesados(c, desde, hasta)
    del_cong = db.del_congelador(c, desde, hasta)
    nuevas = [e for e in m.plan(desde, hasta)
              if e.get("recipeId") and (e["date"], e["entryType"], e["recipeId"]) not in hechos]
    ings = claves_ingredientes(m, c, [e.get("recipe") for e in nuevas]) if nevera else {}
    for e in nuevas:
        clave = (e["date"], e["entryType"], e.get("recipeId"))
        for n in nevera:
            if n["desde"].isoformat() <= e["date"] <= n["hasta"].isoformat() and \
                    lleva_receta(nombre_entrada(e), e["recipeId"], n["clave"], ings):
                db.saca_nevera(c, n["clave"])
        if (e["date"], e["entryType"]) in del_cong:
            db.suma_congelador(c, e["recipeId"], -1)
        elif es_congelable(e.get("recipe")):
            db.suma_congelador(c, e["recipeId"], raciones(e["recipe"]) - 1)
        db.marca_procesado(c, *clave)


def disponible(m: Mealie, c: sqlite3.Connection, lunes: dt.date, hoy: dt.date) -> dict[str, int]:
    """Raciones que habrá en el congelador para la semana de `lunes`: lo que hay, más lo
    que se va a cocinar antes (congelables planificados entre hoy y el domingo
    anterior), menos lo que ya está planificado para comerse hasta el final de esa
    semana (aprobado o en borrador)."""
    stock = dict(db.congelador(c))
    domingo = lunes + dt.timedelta(days=6)

    def suma(rid: str, n: int) -> None:
        stock[rid] = stock.get(rid, 0) + n

    if hoy <= domingo:
        del_cong = db.del_congelador(c, hoy, domingo)
        for e in m.plan(hoy, domingo):
            if not e.get("recipeId"):
                continue
            if (e["date"], e["entryType"]) in del_cong:
                suma(e["recipeId"], -1)
            elif e["date"] < lunes.isoformat() and es_congelable(e.get("recipe")):
                suma(e["recipeId"], raciones(e["recipe"]) - 1)
        recetas = {r["id"]: r for r in m.recetas()}
        for b in db.borrador(c, hoy, lunes - dt.timedelta(days=1)):
            if b["congelador"]:
                suma(b["receta_id"], -1)
            elif es_congelable(recetas.get(b["receta_id"])):
                suma(b["receta_id"], raciones(recetas[b["receta_id"]]) - 1)
    return {k: v for k, v in stock.items() if v > 0}


def platos_congelador(entradas: list[dict], del_cong: set[tuple[str, str]], borrador: list[dict],
                      recetas: dict[str, dict]) -> list[tuple[str, str, str, int | None]]:
    """Lo que mueve el congelador, plato a plato: (fecha, tipo, receta_id, sobran), con
    sobran = None si es una ración que sale del congelador, o las raciones que entran
    al cocinarlo (0 si no es congelable). Entradas de Mealie y filas del borrador."""
    out = [(e["date"], e["entryType"], e["recipeId"],
            None if (e["date"], e["entryType"]) in del_cong
            else raciones(e.get("recipe")) - 1 if es_congelable(e.get("recipe")) else 0)
           for e in entradas if e.get("recipeId")]
    for b in borrador:
        r = recetas.get(b["receta_id"])
        out.append((b["fecha"], b["tipo"], b["receta_id"],
                    None if b["congelador"] else raciones(r) - 1 if es_congelable(r) else 0))
    return out


def sin_respaldo(stock: dict[str, int], platos: list[tuple[str, str, str, int | None]]) -> set[tuple[str, str]]:
    """(fecha, tipo) de las raciones del congelador que no salen de ningún sitio: ni del
    inventario ni de un congelable cocinado antes. Pasa cuando el borrador contó con
    las sobras de un plato que al final no se hizo. `platos` desde hoy (el inventario
    ya lleva aplicado lo de ayer y antes), de platos_congelador."""
    quedan = dict(stock)
    faltan = set()
    for fecha, tipo, rid, sobran in sorted(platos, key=lambda p: (p[0], p[1] != "lunch")):
        if sobran is not None:
            quedan[rid] = quedan.get(rid, 0) + sobran
        elif quedan.get(rid, 0) > 0:
            quedan[rid] -= 1
        else:
            faltan.add((fecha, tipo))
    return faltan


def cocina_borrador(c: sqlite3.Connection, borrador_id: int) -> dict | None:
    """Una ración del congelador del borrador que no está: el plato se cocina."""
    fila = db.borrador_uno(c, borrador_id)
    if fila is None:
        return None
    db.cocina_borrador(c, borrador_id)
    return {"fecha": fila["fecha"], "tipo": fila["tipo"]}


def cocina_aprobado(m: Mealie, c: sqlite3.Connection, entrada_id: int) -> dict:
    """Una ración del congelador aprobada que no está: deja de serlo y se cocina. Entra
    en la compra, se va el aviso de descongelar y, si es congelable, sus raciones de
    más entrarán al congelador al pasar el día. Fuera también la nota de Mealie."""
    e = m.entrada(entrada_id)
    db.borra_del_congelador(c, e["date"], e["entryType"])
    db.marca_descongelado(c, dt.date.fromisoformat(e["date"]), e["entryType"], False)
    nota = (e.get("text") or "").replace("Del congelador", "").strip()
    if nota != (e.get("text") or ""):
        m.cambia_nota(e, nota)
    return {"fecha": e["date"], "tipo": e["entryType"]}


def genera(m: Mealie, c: sqlite3.Connection, lunes: dt.date, hoy: dt.date,
           rng: random.Random | None = None) -> list[dict]:
    """Genera (o regenera) el borrador de la semana de `lunes` en la base de datos.
    Primero coloca lo que hay en el congelador; el resto se sortea. Lo ya aprobado (en
    Mealie) se respeta y cuenta para las reglas; el borrador anterior de esa semana se
    sustituye. Los huecos quitados a mano se quedan libres. Lo de la nevera que ningún
    plato usa va antes del sorteo a un hueco que caiga antes de su fecha límite."""
    rng = rng or random.Random()
    sincroniza(m, c, hoy)
    aprobadas = m.plan(*_semana(lunes))
    db.borra_borrador(c, *_semana(lunes))
    ocupados = {(e["date"], e["entryType"]) for e in aprobadas} | db.huecos_libres(c, *_semana(lunes))
    libres = [(f, t) for f, t in huecos(lunes, hoy) if (f.isoformat(), t) not in ocupados]

    recetas = m.recetas()
    por_id = {r["id"]: r for r in recetas}
    fijas = [por_id[e["recipeId"]] for e in aprobadas if e.get("recipeId") in por_id]
    del_congelador = coloca_congelador(libres, disponible(m, c, lunes, hoy), por_id, rng)
    resto = [i for i in range(len(libres)) if i not in del_congelador]
    # Lo del congelador cuenta para las reglas y no se vuelve a sortear esa semana.
    fijas += list(del_congelador.values())
    recientes = _recientes(m, lunes)
    ings = _ings_si_nevera(m, c, hoy, recetas)
    pendientes = _nevera_sin_plato(m, c, hoy, por_id, ings, extra=[
        (libres[i][0].isoformat(), r.get("name") or "", r["id"]) for i, r in del_congelador.items()])
    de_nevera = coloca_nevera(libres, resto, pendientes, recetas, fijas, recientes, rng, ings)
    resto = [i for i in resto if i not in de_nevera]
    fijas += list(de_nevera.values())
    favoritas = usan_congelado(recetas, {f["clave"] for f in db.congelado_libre(c)})
    sorteo = elige(recetas, [libres[i][1] for i in resto], fijas, recientes, rng, favoritas)
    elegidas: dict[int, tuple[dict, bool]] = {i: (r, True) for i, r in del_congelador.items()}
    elegidas.update({i: (r, False) for i, r in de_nevera.items()})
    elegidas.update({i: (r, False) for i, r in zip(resto, sorteo) if r is not None})
    return [
        db.mete_borrador(c, libres[i][0], libres[i][1], r["id"], congelador=cong)
        for i, (r, cong) in sorted(elegidas.items())
    ]


def cambia(m: Mealie, c: sqlite3.Connection, borrador_id: int, rng: random.Random | None = None,
           hoy: dt.date | None = None) -> dict | None:
    """Sortea otra receta para un plato del borrador, respetando el resto de la semana
    (lo aprobado en Mealie y el resto del borrador). Si era una ración del congelador,
    esa ración se queda congelada para otra semana. Si hay algo en la nevera sin plato
    y el hueco cae a tiempo, sale una receta que lo lleve."""
    rng = rng or random.Random()
    fila = db.borrador_uno(c, borrador_id)
    if fila is None:
        return None
    nueva = _sortea_hueco(m, c, dt.date.fromisoformat(fila["fecha"]), fila["tipo"], rng,
                          sin_borrador=borrador_id, evita=fila["receta_id"], hoy=hoy)
    if nueva is not None:
        db.cambia_borrador(c, borrador_id, nueva["id"])
        fila.update(receta_id=nueva["id"], congelador=0)
    return fila


def _sortea_hueco(m: Mealie, c: sqlite3.Connection, fecha: dt.date, tipo: str, rng: random.Random, *,
                  sin_borrador: int | None = None, evita: str | None = None,
                  hoy: dt.date | None = None) -> dict | None:
    """Una receta para un hueco, respetando el resto de su semana (lo aprobado en Mealie
    y el borrador, salvo la fila `sin_borrador`). `evita` no puede salir. Si algo de
    la nevera no tiene plato y este hueco cae a tiempo, primero una receta que lo lleve."""
    hoy = hoy or dt.date.today()
    lunes = fecha - dt.timedelta(days=fecha.weekday())
    recetas = m.recetas()
    por_id = {r["id"]: r for r in recetas}
    ids = [e.get("recipeId") for e in m.plan(*_semana(lunes))]
    ids += [b["receta_id"] for b in db.borrador(c, *_semana(lunes)) if b["id"] != sin_borrador]
    resto = [por_id[i] for i in ids if i in por_id]
    recientes = _recientes(m, lunes)
    ings = _ings_si_nevera(m, c, hoy, recetas)
    pendientes = [n for n in _nevera_sin_plato(m, c, hoy, por_id, ings, sin_borrador=sin_borrador)
                  if fecha <= n["hasta"]]
    if pendientes:
        r = coloca_nevera([(fecha, tipo)], [0], pendientes, [r for r in recetas if r["id"] != evita],
                          resto, recientes, rng, ings).get(0)
        if r is not None:
            return r
    favoritas = usan_congelado(recetas, {f["clave"] for f in db.congelado_libre(c)})
    return elige(recetas, [tipo], resto, recientes, rng, favoritas,
                 excluye={evita} if evita else set())[0]


def quita_borrador(c: sqlite3.Connection, borrador_id: int) -> dict | None:
    """Quita un plato del borrador y deja su hueco libre. Si era una ración del
    congelador, se queda congelada para otra semana. Devuelve lo quitado (para deshacer)."""
    fila = db.borrador_uno(c, borrador_id)
    if fila is None:
        return None
    db.borra_borrador_id(c, borrador_id)
    db.marca_libre(c, fila["fecha"], fila["tipo"], True)
    return {"fecha": fila["fecha"], "tipo": fila["tipo"], "receta_id": fila["receta_id"],
            "congelador": bool(fila["congelador"]), "aprobado": False}


def quita_aprobado(m: Mealie, c: sqlite3.Connection, entrada_id: int) -> dict:
    """Borra un plato aprobado de Mealie y deja su hueco libre. Si era una ración del
    congelador, ya no se cuenta como comida; lo apartado del congelador para él queda
    libre. Devuelve lo quitado (para deshacer)."""
    e = m.entrada(entrada_id)
    fecha = dt.date.fromisoformat(e["date"])
    cong = (e["date"], e["entryType"]) in db.del_congelador(c, fecha, fecha)
    m.borra_entrada(entrada_id)
    db.borra_del_congelador(c, e["date"], e["entryType"])
    db.borra_reservas(c, e["date"], e["entryType"])
    db.marca_libre(c, e["date"], e["entryType"], True)
    return {"fecha": e["date"], "tipo": e["entryType"], "receta_id": e.get("recipeId"),
            "congelador": cong, "aprobado": True}


def pon(m: Mealie, c: sqlite3.Connection, fecha: dt.date, tipo: str, receta_id: str | None = None, *,
        congelador: bool = False, aprobado: bool = False, rng: random.Random | None = None,
        hoy: dt.date | None = None) -> dict | None:
    """Vuelve a ocupar un hueco libre. Con `receta_id` (deshacer un Quitar) se repone
    tal cual: en Mealie si estaba aprobado, en el borrador si no. Sin ella, se sortea
    una receta y va al borrador, para aprobarla como el resto. Si el hueco ya está
    ocupado, solo deja de estar libre. Devuelve la fila del borrador o la entrada creada."""
    db.marca_libre(c, fecha.isoformat(), tipo, False)
    ocupado = any(e["entryType"] == tipo for e in m.plan(fecha, fecha)) or \
        any(b["tipo"] == tipo for b in db.borrador(c, fecha, fecha))
    if ocupado:
        return None
    if receta_id and aprobado:
        e = m.crea_entrada(fecha, tipo, receta_id, "Del congelador" if congelador else "")
        if congelador:
            db.marca_del_congelador(c, fecha.isoformat(), tipo, receta_id)
        return e
    if not receta_id:
        nueva = _sortea_hueco(m, c, fecha, tipo, rng or random.Random(), hoy=hoy)
        if nueva is None:
            return None
        receta_id, congelador = nueva["id"], False
    return db.mete_borrador(c, fecha, tipo, receta_id, congelador=congelador)


def aprueba(m: Mealie, c: sqlite3.Connection, hoy: dt.date) -> int:
    """Pasa el borrador a Mealie desde `hoy`. Si entretanto alguien ocupó ese hueco
    en Mealie, gana lo de Mealie. Lo de días pasados se descarta. Las raciones del
    congelador quedan apuntadas como tales (y en Mealie llevan la nota). Un plato
    cuya receta ya no existe en Mealie (borrada o rehecha) se salta y deja su hueco
    vacío, en vez de tumbar la aprobación entera."""
    db.borra_borrador(c, dt.date.min, hoy - dt.timedelta(days=1))
    filas = db.borrador(c, hoy, dt.date.max)
    if not filas:
        return 0
    hasta = dt.date.fromisoformat(filas[-1]["fecha"])
    ocupados = {(e["date"], e["entryType"]) for e in m.plan(hoy, hasta)}
    n = 0
    for f in filas:
        if (f["fecha"], f["tipo"]) not in ocupados:
            try:
                m.crea_entrada(dt.date.fromisoformat(f["fecha"]), f["tipo"], f["receta_id"],
                               "Del congelador" if f["congelador"] else "")
            except httpx.HTTPStatusError as e:
                if e.response.status_code != 404:
                    raise
                print(f"aprobar: la receta {f['receta_id']} ya no existe en Mealie; "
                      f"{f['fecha']} {f['tipo']} queda vacío")
                db.borra_borrador_id(c, f["id"])
                continue
            if f["congelador"]:
                db.marca_del_congelador(c, f["fecha"], f["tipo"], f["receta_id"])
            n += 1
        db.borra_borrador_id(c, f["id"])
    return n


def descarta(c: sqlite3.Connection) -> int:
    """Borra el borrador entero (incluido lo que quedara de días pasados)."""
    return db.borra_borrador(c, dt.date.min)


def main() -> None:
    ap = argparse.ArgumentParser(description="Genera el borrador semanal")
    ap.add_argument("--lunes", type=dt.date.fromisoformat, help="lunes de la semana (por defecto, el próximo)")
    ap.add_argument("--simular", action="store_true", help="solo muestra el sorteo; no guarda nada")
    ap.add_argument("--avisar", action="store_true", help="avisa al móvil de que hay borrador nuevo")
    args = ap.parse_args()
    hoy = dt.date.today()
    lunes = args.lunes or proximo_lunes(hoy)
    with Mealie(os.environ["MEALIE_URL"], os.environ["MEALIE_TOKEN"]) as m:
        recetas = {r["id"]: r for r in m.recetas()}
        if args.simular:
            hs = huecos(lunes, hoy)
            elegidas = elige(list(recetas.values()), [t for _, t in hs], [], _recientes(m, lunes), random.Random())
            filas = [{"fecha": f.isoformat(), "tipo": t, "receta_id": r["id"] if r else None}
                     for (f, t), r in zip(hs, elegidas)]
        else:
            with db.conexion() as c:
                filas = genera(m, c, lunes, hoy)
            print(f"Borrador semana {lunes}: {len(filas)} platos")
            if args.avisar:
                avisos.avisa_borrador(len(filas), lunes)
    for f in filas:
        r = recetas.get(f["receta_id"]) or {}
        cats = ",".join(x["slug"] for x in r.get("recipeCategory") or [])
        print(f"  {f['fecha']} {f['tipo']:<6} {r.get('name', '—')}  ({cats}) [{', '.join(sorted(_slugs(r)))}]")


if __name__ == "__main__":
    main()
