"""API + panel web de comidas (capa fina sobre Mealie y HA).

El navegador nunca ve los tokens: todo pasa por aquí. El estado propio del panel
(borrador, descongelado) vive en SQLite (panel/db.py).
"""

from __future__ import annotations

import datetime as dt
import os
import re
from fractions import Fraction
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import config, db, generar, ingredientes
from .ha import HA
from .mealie import TIPOS_PANEL, Mealie, a_posponer, tiene_etiqueta

app = FastAPI(title="comidas", docs_url="/api/docs")
_ESTATICO = Path(__file__).with_name("static")
_TZ = ZoneInfo(os.environ.get("TZ", "Europe/Madrid"))
# Días de plan que se cargan hacia delante: posponer corre toda la secuencia y la
# pestaña Semana los muestra.
_HORIZONTE = 14
# Días hacia atrás en los que un plato sin valorar sale en "Puntúa".
_PUNTUA_DIAS = 7


def _cliente() -> Mealie:
    return Mealie(os.environ["MEALIE_URL"], os.environ["MEALIE_TOKEN"])


def _hoy() -> dt.date:
    return dt.datetime.now(_TZ).date()


def _etiqueta_congelable() -> str:
    return os.environ.get("ETIQUETA_CONGELABLE", config.ETIQUETA_CONGELABLE)


def _publica() -> str:
    return (os.environ.get("MEALIE_PUBLIC_URL") or os.environ.get("MEALIE_URL", "")).rstrip("/")


def _url_receta(slug: str) -> str:
    return f"{_publica()}/g/{os.environ.get('MEALIE_GROUP_SLUG', 'home')}/r/{slug}"


def _url_foto(receta: dict) -> str | None:
    """Foto de la receta (los medios de Mealie son públicos; la carga el navegador)."""
    if not receta.get("image"):
        return None
    return f"{_publica()}/api/media/recipes/{receta['id']}/images/min-original.webp?v={receta['image']}"


_UNIDADES = ((r"\bhours?\b|\bhrs?\b", "h"), (r"\bminutes?\b|\bmins?\b", "min"))


def _tiempo(texto: str | None) -> str | None:
    """Mealie guarda el tiempo como texto libre y en inglés ("1 hour 20 minutes")."""
    if not texto:
        return None
    for patron, unidad in _UNIDADES:
        texto = re.sub(patron, unidad, texto, flags=re.IGNORECASE)
    return texto


def _entrada(e: dict, valoraciones: dict[str, float], *, borrador: bool = False) -> dict:
    """Entrada del plan (de Mealie o del borrador) reducida a lo que pinta el panel."""
    r = e.get("recipe") or {}
    return {
        "id": e["id"],   # id de Mealie, o id del borrador si borrador=True
        "fecha": e["date"],
        "tipo": e["entryType"],
        "titulo": r.get("name") or e.get("title") or "",
        "nota": e.get("text") or "",
        "borrador": borrador,
        "slug": r.get("slug"),
        "receta_id": r.get("id"),
        "url": _url_receta(r["slug"]) if r.get("slug") else None,
        "foto": _url_foto(r) if r else None,
        "tiempo": _tiempo(r.get("totalTime")),
        "congelable": tiene_etiqueta(e, _etiqueta_congelable()),
        "raciones": generar.raciones(r) if r else None,
        "estrellas": valoraciones.get(r.get("id")) if r else None,
    }


def _nota(c: dict) -> dict:
    """Comentario de Mealie reducido: las notas de "cómo salió" de una receta."""
    return {"texto": c.get("text") or "", "fecha": (c.get("createdAt") or "")[:10],
            "autor": (c.get("user") or {}).get("username")}


def _como_entrada(fila: dict, recetas: dict[str, dict]) -> dict:
    """Fila del borrador con la forma de una entrada de Mealie."""
    return {"id": fila["id"], "date": fila["fecha"], "entryType": fila["tipo"], "text": "",
            "recipe": recetas.get(fila["receta_id"])}


def _por_valorar(entradas: list[dict], desde: dt.date, hoy: dt.date) -> list[dict]:
    """Platos comidos entre `desde` y ayer cuya receta sigue sin valorar, del más
    reciente al más antiguo y una vez por receta (la valoración es de la receta).
    Las raciones del congelador no cuentan: son la segunda vuelta de algo ya hecho."""
    vistas: set[str] = set()
    fuera = []
    for e in sorted(entradas, key=lambda e: (e["fecha"], e["tipo"] == "dinner"), reverse=True):
        if not (desde.isoformat() <= e["fecha"] < hoy.isoformat()) or not e["slug"]:
            continue
        if e["estrellas"] or e["del_congelador"] or e["borrador"] or e["receta_id"] in vistas:
            continue
        vistas.add(e["receta_id"])
        fuera.append(e)
    return fuera


@app.get("/api/health")
def health() -> dict:
    return {"ok": True}


@app.get("/api/plan")
def plan() -> JSONResponse:
    """Hoy, mañana (para descongelar), lo de la última semana por valorar, la semana y el congelador.
    El borrador pendiente se mezcla con el plan de Mealie, marcado como tal. Las
    raciones del congelador llevan `del_congelador`."""
    hoy = _hoy()
    desde, manana = hoy - dt.timedelta(days=_PUNTUA_DIAS), hoy + dt.timedelta(days=1)
    hasta = hoy + dt.timedelta(days=_HORIZONTE)
    with _cliente() as m:
        with db.conexion() as c:
            generar.sincroniza(m, c, hoy)
            filas = db.borrador(c, hoy, hasta)
            frigo = db.descongelados(c, manana)
            del_cong = db.del_congelador(c, desde, hasta)
            stock = db.congelador(c)
            libres = db.huecos_libres(c, hoy, hasta)
            inventario = db.congelados(c)
            apartados = db.reservas(c, hoy, hasta)
            nevera = db.nevera(c)
        crudo = [e for e in m.plan(desde, hasta) if e["entryType"] in TIPOS_PANEL]
        valoraciones = m.mis_valoraciones()
        recetas = {r["id"]: r for r in m.recetas()} if (filas or stock or nevera) else {}
        # Las notas de cada receta se enseñan en el borrador, para decidir al revisarlo.
        comentarios = m.comentarios() if filas else []
        # Lo de la nevera se busca también en los ingredientes de los platos que llegan a tiempo.
        ings: generar.Ingredientes = {}
        if nevera:
            tope = max(n["hasta"] for n in nevera).isoformat()
            rs = [e.get("recipe") for e in crudo if hoy.isoformat() <= e["date"] <= tope]
            rs += [recetas.get(f["receta_id"]) for f in filas if f["fecha"] <= tope]
            with db.conexion() as c:
                ings = generar.claves_ingredientes(m, c, [r for r in rs if r])
    notas: dict[str, list[dict]] = {}
    for c in comentarios:
        notas.setdefault(c.get("recipeId"), []).append(_nota(c))
    nombres = {(f["clave"], f["unidad"]): f["nombre"] for f in inventario}
    texto_apartado = lambda a: ingredientes.texto_con_cantidad(  # noqa: E731
        nombres.get((a["clave"], a["unidad"]), a["clave"]), a["cantidad"], a["unidad"])
    sacar: dict[tuple[str, str, str], list[str]] = {}
    for a in apartados:
        sacar.setdefault((a["fecha"], a["tipo"], a["receta_id"]), []).append(texto_apartado(a))
    # Raciones del congelador que no salen de ningún sitio (el borrador contó con las
    # sobras de algo que no se hizo): ni se descongelan ni se dejan fuera de la compra
    # sin avisar.
    faltan = generar.sin_respaldo(stock, generar.platos_congelador(
        [e for e in crudo if e["date"] >= hoy.isoformat()], del_cong, filas, recetas))
    entradas = [{**_entrada(e, valoraciones), "del_congelador": (e["date"], e["entryType"]) in del_cong,
                 "no_consta": (e["date"], e["entryType"]) in faltan,
                 "congelados": sacar.get((e["date"], e["entryType"], e.get("recipeId")), [])}
                for e in crudo]
    entradas += [{**_entrada(_como_entrada(f, recetas), valoraciones, borrador=True),
                  "del_congelador": bool(f["congelador"]), "no_consta": (f["fecha"], f["tipo"]) in faltan,
                  "notas_receta": notas.get(f["receta_id"], [])}
                 for f in filas]
    entradas.sort(key=lambda e: (e["fecha"], e["tipo"] != "lunch"))
    # Nevera: qué platos usan cada cosa a tiempo (desde hoy hasta su fecha límite).
    a_tiempo = lambda n, e: hoy.isoformat() <= e["fecha"] <= n["hasta"].isoformat() \
        and generar.lleva_receta(e["titulo"], e["receta_id"], n["clave"], ings)  # noqa: E731
    for e in entradas:
        e["nevera"] = [n["nombre"] for n in nevera if a_tiempo(n, e)]
    del_dia = lambda d: [e for e in entradas if e["fecha"] == d.isoformat()]  # noqa: E731
    # Si algo acabó en un hueco quitado (p. ej. al posponer), manda el plato.
    libres -= {(e["fecha"], e["tipo"]) for e in entradas}
    return JSONResponse({
        "hoy": hoy.isoformat(),
        "comidas_hoy": del_dia(hoy),
        "por_valorar": _por_valorar(entradas, desde, hoy),
        "descongelar": [{**e, "descongelado": e["tipo"] in frigo} for e in del_dia(manana)
                        if e["del_congelador"] or e.get("congelados")],
        # Desde el lunes de esta semana: lo ya comido se ve (atenuado) en el Plan.
        "semana": [e for e in entradas if e["fecha"] >= (hoy - dt.timedelta(days=hoy.weekday())).isoformat()],
        "huecos_libres": [{"fecha": f, "tipo": t} for f, t in sorted(libres)],
        "congelador": sorted(
            ({"receta_id": rid, "raciones": n, "nombre": (recetas.get(rid) or {}).get("name", "¿receta borrada?"),
              "slug": (recetas.get(rid) or {}).get("slug")} for rid, n in stock.items()),
            key=lambda x: x["nombre"]),
        # Ingredientes sueltos, con los platos para los que ya están apartados.
        "congelado": [
            {"clave": f["clave"], "unidad": f["unidad"], "nombre": f["nombre"],
             "texto": ingredientes.texto_con_cantidad(f["nombre"], f["cantidad"], f["unidad"]),
             "cantidad": _cantidad_json(f["cantidad"]),
             "apartado": [{"fecha": e["fecha"], "tipo": e["tipo"], "titulo": e["titulo"]}
                          for a in apartados if (a["clave"], a["unidad"]) == (f["clave"], f["unidad"])
                          for e in entradas if (e["fecha"], e["tipo"], e["receta_id"]) == (a["fecha"], a["tipo"], a["receta_id"])]}
            for f in inventario
        ],
        # Ingredientes frescos con fecha límite; sin `platos`, el panel avisa en Hoy.
        "nevera": [
            {"clave": n["clave"], "nombre": n["nombre"], "hasta": n["hasta"].isoformat(),
             "platos": [{"fecha": e["fecha"], "tipo": e["tipo"], "titulo": e["titulo"], "borrador": e["borrador"]}
                        for e in entradas if a_tiempo(n, e)]}
            for n in nevera
        ],
    })


class Nevera(BaseModel):
    texto: str = Field(min_length=1, max_length=200)
    hasta: dt.date   # último día en que se puede comer


@app.post("/api/nevera")
def a_la_nevera(n: Nevera) -> dict:
    """Apunta algo fresco en la nevera ("alitas de pollo") con su fecha límite. El
    borrador le busca un plato a tiempo; si ya estaba, se cambia la fecha."""
    hoy = _hoy()
    if n.hasta < hoy:
        raise HTTPException(422, "Esa fecha ya ha pasado")
    nombre = n.texto.strip()
    linea = ingredientes.parsea_congelado(nombre)
    clave = ingredientes.clave(linea.nombre) if linea else ""
    if not clave:
        raise HTTPException(422, "No entiendo qué es")
    nombre = nombre[:1].upper() + nombre[1:]
    with db.conexion() as c:
        db.mete_nevera(c, clave, nombre, n.hasta, hoy)
    return {"clave": clave, "nombre": nombre, "hasta": n.hasta.isoformat()}


class QuitaNevera(BaseModel):
    clave: str


@app.post("/api/nevera/quitar")
def quita_nevera(q: QuitaNevera) -> dict:
    """Se gastó o se tiró: fuera de la nevera."""
    with db.conexion() as c:
        return {"quitado": db.saca_nevera(c, q.clave)}


class Congelar(BaseModel):
    texto: str = Field(min_length=1, max_length=200)


@app.post("/api/congelado")
def congela(p: Congelar) -> dict:
    """Mete un ingrediente suelto en el congelador: "1 filete de lubina", "Lubina (1 filete)"."""
    linea = ingredientes.parsea_congelado(p.texto)
    if linea is None or not ingredientes.clave(linea.nombre):
        raise HTTPException(422, "No entiendo qué es")
    with db.conexion() as c:
        db.mete_congelado(c, ingredientes.clave(linea.nombre), linea.unidad, linea.nombre, linea.cantidad)
    return {"texto": ingredientes.texto_con_cantidad(linea.nombre, linea.cantidad, linea.unidad)}


class AjusteCongelado(BaseModel):
    clave: str
    unidad: str | None = None
    delta: int | None = Field(None, ge=-20, le=20)   # None = quitarlo del todo


@app.post("/api/congelado/ajuste")
def ajusta_congelado(a: AjusteCongelado) -> dict:
    """Corrección a mano: − / + de uno en uno, o quitarlo (se gastó, se tiró…)."""
    with db.conexion() as c:
        queda = db.suma_congelado(c, a.clave, a.unidad, None if a.delta is None else Fraction(a.delta))
    return {"cantidad": _cantidad_json(queda)}


class Ajuste(BaseModel):
    delta: int = Field(ge=-20, le=20)


@app.post("/api/congelador/{receta_id}")
def ajusta_congelador(receta_id: str, a: Ajuste) -> dict:
    """Corrección a mano del inventario (se tiró algo, se congeló fuera del plan…)."""
    with db.conexion() as c:
        return {"raciones": db.suma_congelador(c, receta_id, a.delta)}


class Posponer(BaseModel):
    dias: int = Field(1, ge=-7, le=7)


@app.post("/api/plan/{entrada_id}/posponer")
def posponer(entrada_id: int, p: Posponer) -> dict:
    """Corre `dias` la entrada de Mealie y todas las posteriores del mismo tipo (y con
    ellas el borrador y lo descongelado). Devuelve los ids movidos; deshacer = la
    misma llamada con días en negativo sobre la misma entrada."""
    with _cliente() as m:
        entrada = m.entrada(entrada_id)
        desde = dt.date.fromisoformat(entrada["date"])
        mover = a_posponer(m.plan(desde, desde + dt.timedelta(days=60)), entrada)
        # Al adelantar, de la más antigua a la más nueva; al retrasar, al revés: así
        # nunca coinciden dos entradas del mismo tipo el mismo día a mitad de camino.
        mover.sort(key=lambda e: e["date"], reverse=p.dias > 0)
        for e in mover:
            m.mueve_entrada(e, p.dias)
    with db.conexion() as c:
        db.desplaza(c, entrada["entryType"], desde, p.dias)
    return {"movidas": [e["id"] for e in mover]}


class Descongelado(BaseModel):
    fecha: dt.date
    tipo: str = Field(pattern="^(lunch|dinner)$")
    hecho: bool = True


@app.post("/api/descongelado")
def descongelado(d: Descongelado) -> dict:
    """Lo de esa comida ya está (o ya no está) en el frigo."""
    with db.conexion() as c:
        db.marca_descongelado(c, d.fecha, d.tipo, d.hecho)
    return {"ok": True}


class Generar(BaseModel):
    lunes: dt.date | None = None   # por defecto, el próximo lunes


@app.post("/api/borrador/generar")
def genera_borrador(g: Generar) -> dict:
    """Genera (o regenera) el borrador de una semana. Lo mismo que hace el timer del
    domingo; lo ya aprobado en Mealie se respeta."""
    hoy = _hoy()
    lunes = g.lunes or generar.proximo_lunes(hoy)
    if lunes.weekday() != 0:
        raise HTTPException(422, "lunes debe ser un lunes")
    with _cliente() as m, db.conexion() as c:
        creadas = generar.genera(m, c, lunes, hoy)
    return {"lunes": lunes.isoformat(), "creadas": len(creadas)}


@app.post("/api/borrador/{borrador_id}/cambiar")
def cambia_borrador(borrador_id: int) -> dict:
    with _cliente() as m, db.conexion() as c:
        if generar.cambia(m, c, borrador_id, hoy=_hoy()) is None:
            raise HTTPException(404, "Ese plato ya no está en el borrador")
    return {"ok": True}


@app.post("/api/borrador/{borrador_id}/quitar")
def quita_borrador(borrador_id: int) -> dict:
    """Quita un plato del borrador y deja el hueco libre (el borrador no lo rellena)."""
    with db.conexion() as c:
        quitado = generar.quita_borrador(c, borrador_id)
    if quitado is None:
        raise HTTPException(404, "Ese plato ya no está en el borrador")
    return quitado


@app.post("/api/plan/{entrada_id}/quitar")
def quita_aprobado(entrada_id: int) -> dict:
    """Borra un plato aprobado de Mealie y deja el hueco libre. Devuelve lo quitado
    para deshacer con /api/huecos/poner."""
    with _cliente() as m, db.conexion() as c:
        return generar.quita_aprobado(m, c, entrada_id)


@app.post("/api/borrador/{borrador_id}/cocinar")
def cocina_borrador(borrador_id: int) -> dict:
    """Una ración del congelador que no está: el plato se cocina (y entra en la compra)."""
    with db.conexion() as c:
        r = generar.cocina_borrador(c, borrador_id)
    if r is None:
        raise HTTPException(404, "Ese plato ya no está en el borrador")
    return r


@app.post("/api/plan/{entrada_id}/cocinar")
def cocina_aprobado(entrada_id: int) -> dict:
    with _cliente() as m, db.conexion() as c:
        return generar.cocina_aprobado(m, c, entrada_id)


class Poner(BaseModel):
    fecha: dt.date
    tipo: str = Field(pattern="^(lunch|dinner)$")
    receta_id: str | None = None   # deshacer un Quitar; sin ella, se sortea
    congelador: bool = False
    aprobado: bool = False


@app.post("/api/huecos/poner")
def pon_hueco(p: Poner) -> dict:
    """Vuelve a ocupar un hueco libre: deshace un Quitar o sortea un plato al borrador."""
    with _cliente() as m, db.conexion() as c:
        r = generar.pon(m, c, p.fecha, p.tipo, p.receta_id, congelador=p.congelador, aprobado=p.aprobado,
                        hoy=_hoy())
    return {"puesto": r is not None}


@app.post("/api/borrador/aprobar")
def aprueba_borrador() -> dict:
    with _cliente() as m, db.conexion() as c:
        n = generar.aprueba(m, c, _hoy())
    return {"aprobadas": n}


@app.delete("/api/borrador")
def descarta_borrador() -> dict:
    with db.conexion() as c:
        n = generar.descarta(c)
    return {"descartadas": n}


@app.get("/api/recetas/{slug}")
def receta(slug: str) -> dict:
    """Receta para cocinar desde el panel: ingredientes y pasos tal cual están en Mealie."""
    with _cliente() as m:
        r = m.receta(slug)
        comentarios = m.comentarios_receta(slug)
    return {
        "comentarios": [_nota(c) for c in sorted(comentarios, key=lambda c: c.get("createdAt") or "", reverse=True)],
        "nombre": r.get("name"),
        "url": _url_receta(slug),
        "raciones": r.get("recipeServings") or None,
        "preparacion": _tiempo(r.get("prepTime")),
        "coccion": _tiempo(r.get("performTime") or r.get("cookTime")),
        "total": _tiempo(r.get("totalTime")),
        # Una línea con `titulo` y sin texto es una cabecera de sección ("Para la salsa").
        "ingredientes": [
            {"titulo": i.get("title") or None,
             "texto": (i.get("display") or i.get("note") or "").strip()}
            for i in r.get("recipeIngredient") or []
        ],
        "pasos": [
            {"titulo": p.get("title") or None, "texto": (p.get("text") or "").strip()}
            for p in r.get("recipeInstructions") or []
            if (p.get("text") or "").strip()
        ],
        "notas": [{"titulo": n.get("title") or None, "texto": n.get("text") or ""} for n in r.get("notes") or []
                  if n.get("text")],
    }


class Nota(BaseModel):
    texto: str = Field(min_length=1, max_length=500)


@app.post("/api/recetas/{slug}/nota")
def anota(slug: str, n: Nota) -> dict:
    """Nota de "cómo salió" como comentario de la receta en Mealie."""
    with _cliente() as m:
        c = m.comenta(m.receta(slug)["id"], n.texto.strip())
    return _nota(c)


class Valoracion(BaseModel):
    estrellas: float = Field(ge=0, le=5)


@app.post("/api/recetas/{slug}/valoracion")
def valora(slug: str, v: Valoracion) -> dict:
    with _cliente() as m:
        m.valora(m.yo()["id"], slug, v.estrellas)
    return {"ok": True}


def _ha() -> HA:
    return HA(
        os.environ["HA_URL"],
        os.environ["HA_TOKEN"],
        os.environ.get("HA_TODO_ENTITY", "todo.lista_de_la_compra"),
    )


@app.get("/api/compra")
def compra() -> JSONResponse:
    with _ha() as h:
        items = h.items()
    return JSONResponse({
        "items": [
            {"id": i["uid"], "texto": i.get("summary") or "", "hecho": i.get("status") == "completed"}
            for i in items
        ],
    })


class Marca(BaseModel):
    hecho: bool


@app.put("/api/compra/{uid}")
def marca(uid: str, b: Marca) -> dict:
    with _ha() as h:
        h.marca(uid, b.hecho)
    return {"ok": True}


class Nuevo(BaseModel):
    texto: str = Field(min_length=1, max_length=200)


@app.post("/api/compra")
def anade(n: Nuevo) -> dict:
    with _ha() as h:
        h.anade(n.texto.strip())
    return {"ok": True}


def _platos_compra(m: Mealie, c, hoy: dt.date) -> tuple[list[dict], int]:
    """Platos aprobados de los próximos días cuyos ingredientes aún no se pasaron a
    la compra, y cuántos ya se pasaron."""
    hasta = hoy + dt.timedelta(days=config.DIAS_COMPRA - 1)
    hechos = db.compra_hecha(c, hoy, hasta)
    # Lo que sale del congelador no se compra.
    del_cong = db.del_congelador(c, hoy, hasta)
    platos = [e for e in m.plan(hoy, hasta) if e["entryType"] in TIPOS_PANEL and e.get("recipe")
              and (e["date"], e["entryType"]) not in del_cong]
    pendientes = [e for e in platos if (e["date"], e["entryType"], e["recipeId"]) not in hechos]
    return pendientes, len(platos) - len(pendientes)


def _cantidad_json(c: Fraction | None) -> str | None:
    return None if c is None else str(c)


@app.get("/api/compra/plan")
def compra_del_plan() -> JSONResponse:
    """Propuesta de compra con los ingredientes del plan aprobado (vista previa: no
    añade nada). Básicos, opcionales y lo ya pendiente en la lista salen desmarcados.
    Lo que hay en el congelador (y no está apartado para otro plato) también: si
    cubre solo una parte, se propone comprar el resto. `apartar` es lo que se toma
    del congelador para cada plato si se pasa la compra así. Lo que está en la nevera
    para los platos que caen antes de su fecha límite sale aparte (`nevera`), desmarcado."""
    hoy = _hoy()
    with _cliente() as m, db.conexion() as c:
        platos, ya_hechos = _platos_compra(m, c, hoy)
        libre = db.congelado_libre(c)
        nevera = [n for n in db.nevera(c) if n["hasta"] >= hoy]
        recetas = {}
        for e in platos:
            slug = e["recipe"]["slug"]
            if slug not in recetas:
                recetas[slug] = m.receta(slug)
    with _ha() as h:
        en_lista = {ingredientes.clave(i.get("summary") or "") for i in h.items() if i.get("status") != "completed"}
    pares, de_nevera = ingredientes.separa_nevera(
        [((e["date"], e["entryType"], e["recipeId"]), recetas[e["recipe"]["slug"]]) for e in platos], nevera)
    items = ingredientes.agrega([r for _, r in pares])
    en_nevera = ingredientes.agrega(de_nevera)
    claves_nevera = {it.clave for it in en_nevera}
    apartado, cubiertas = ingredientes.reparte_congelado(pares, libre)

    def item(it: ingredientes.Item) -> dict:
        suyo = [a for a in apartado if a.clave == it.clave]
        out = {
            "texto": it.texto(), "nombre": it.nombre, "cantidad": it.cantidad(), "recetas": it.recetas,
            "basico": it.basico, "opcional": it.opcional, "en_lista": it.clave in en_lista,
            "marcado": not (it.basico or it.opcional or it.clave in en_lista),
            "congelador": None, "parcial": False, "apartar": [],
            # En la nevera para otros platos: esto es para los que caen después.
            "nevera": False, "nevera_parte": it.clave in claves_nevera,
        }
        if not suyo:
            return out
        # Lo que se saca, junto por unidad, y lo que falta por comprar.
        sacado: dict[str | None, Fraction | None] = {}
        for a in suyo:
            if a.unidad in sacado and sacado[a.unidad] is None:
                continue
            sacado[a.unidad] = None if a.cantidad is None else sacado.get(a.unidad, Fraction(0)) + a.cantidad
        # "1 filete"; vacío si lo congelado no lleva cantidad.
        out["congelador"] = " + ".join(filter(None, (ingredientes.fmt_cantidad(q, u) for u, q in sacado.items())))
        out["apartar"] = [{"fecha": a.plato[0], "tipo": a.plato[1], "receta_id": a.plato[2], "clave": a.clave,
                           "unidad": a.unidad, "cantidad": _cantidad_json(a.cantidad)} for a in suyo]
        if it.clave in cubiertas:
            out["marcado"] = False
        else:
            resto = dict(it.cantidades)
            for u, q in sacado.items():
                if u in resto and q is not None:
                    resto[u] -= q
            out["parcial"] = True
            out["texto"] = ingredientes.Item(it.clave, it.nombre, resto).texto()
        return out

    return JSONResponse({
        "desde": hoy.isoformat(),
        "hasta": (hoy + dt.timedelta(days=config.DIAS_COMPRA - 1)).isoformat(),
        "ya_hechos": ya_hechos,
        "platos": [{"fecha": e["date"], "tipo": e["entryType"], "receta_id": e["recipeId"],
                    "titulo": e["recipe"]["name"]} for e in platos],
        "items": [item(it) for it in items] + [
            {"texto": it.texto(), "nombre": it.nombre, "cantidad": it.cantidad(), "recetas": it.recetas,
             "basico": it.basico, "opcional": it.opcional, "en_lista": it.clave in en_lista, "marcado": False,
             "congelador": None, "parcial": False, "apartar": [], "nevera": True, "nevera_parte": False}
            for it in en_nevera],
    })


class Apartar(BaseModel):
    fecha: dt.date
    tipo: str = Field(pattern="^(lunch|dinner)$")
    receta_id: str
    clave: str
    unidad: str | None = None
    cantidad: str | None = None   # fracción ("1", "1/2"); None = sin cantidad


class PasarCompra(BaseModel):
    textos: list[str] = Field(max_length=200)
    platos: list[tuple[dt.date, str, str]]   # (fecha, tipo, receta_id) de la vista previa
    apartar: list[Apartar] = []              # lo que se saca del congelador en vez de comprarlo


@app.post("/api/compra/plan")
def pasa_a_compra(p: PasarCompra) -> dict:
    """Añade a la lista de HA lo marcado, aparta del congelador lo que no se compra y
    apunta esos platos como ya pasados."""
    with _ha() as h:
        for t in p.textos:
            if t.strip():
                h.anade(t.strip())
    with db.conexion() as c:
        db.marca_compra_hecha(c, [(f.isoformat(), t, r) for f, t, r in p.platos])
        for a in p.apartar:
            db.reserva(c, a.fecha.isoformat(), a.tipo, a.receta_id, a.clave, a.unidad,
                       None if a.cantidad is None else Fraction(a.cantidad))
    return {"anadidos": len([t for t in p.textos if t.strip()]), "platos": len(p.platos), "apartados": len(p.apartar)}


@app.delete("/api/compra/comprados")
def vacia_comprados() -> dict:
    with _ha() as h:
        h.vacia_completados()
    return {"ok": True}


app.mount("/static", StaticFiles(directory=_ESTATICO), name="static")


@app.get("/")
def index() -> FileResponse:
    return FileResponse(_ESTATICO / "index.html", headers={"Cache-Control": "no-cache"})
