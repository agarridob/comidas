"""Tests de la nevera: ingredientes frescos con fecha límite."""

from __future__ import annotations

import datetime as dt
import random

import httpx
import pytest
from fastapi.testclient import TestClient

from panel import app as app_mod
from panel import db, generar, ingredientes
from panel.mealie import Mealie
from tests.test_generar import DOMINGO_ANTES, LUNES, PlanFake, _receta, _recetario
from tests.test_panel import FakeHA, FakeMealie
from tests.test_panel import HOY as HOY_PANEL
from tests.test_panel import _d
from panel.ha import HA

MARTES = LUNES + dt.timedelta(days=1)


def _alitas(i=70, nombre="Alitas de pollo al horno", cats=("cena",)) -> dict:
    return {**_receta(i, cats=cats), "name": nombre}


@pytest.fixture
def fake():
    return PlanFake(_recetario() + [_alitas(), _alitas(71, "Alitas con miel", cats=("comida", "cena"))])


@pytest.fixture
def m(fake):
    return Mealie("http://mealie", "t", transport=httpx.MockTransport(fake))


def _apunta(c, texto="alitas", hasta=MARTES, hoy=DOMINGO_ANTES):
    db.mete_nevera(c, ingredientes.clave(texto), texto, hasta, hoy)


def test_usa_por_palabras_enteras():
    assert generar.usa("Alitas de pollo al horno", "alita")
    assert generar.usa("Alitas de pollo al horno", "alita de pollo")
    assert not generar.usa("Pollo al curry", "alita")
    assert not generar.usa("Polloalcurry", "pollo")


@pytest.mark.parametrize("semilla", range(20))
def test_genera_pone_lo_de_la_nevera_antes_de_la_fecha(fake, m, semilla):
    with db.conexion() as c:
        _apunta(c)
        filas = generar.genera(m, c, LUNES, DOMINGO_ANTES, random.Random(semilla))
        alitas = [f for f in filas if f["receta_id"] in ("r70", "r71")]
        assert alitas and min(f["fecha"] for f in alitas) <= MARTES.isoformat()
        assert len(filas) == 11


def test_genera_no_repite_si_ya_hay_plato(fake, m):
    """La cena de hoy (domingo) ya lleva alitas: no hace falta otra el lunes."""
    fake.mete(DOMINGO_ANTES, "dinner", "r70")
    with db.conexion() as c:
        _apunta(c)
        pendientes = generar._nevera_sin_plato(m, c, DOMINGO_ANTES, {}, {})
        assert pendientes == []


def test_coloca_nevera_sin_hueco_a_tiempo():
    hs = [(LUNES, "lunch"), (LUNES + dt.timedelta(days=3), "dinner")]
    item = {"clave": "alita", "nombre": "Alitas", "hasta": LUNES, "desde": LUNES}
    # Solo hay hueco de cena el jueves, y caducan el lunes: no se coloca.
    out = generar.coloca_nevera(hs, [1], [item], [_alitas()], [], set(), random.Random(0))
    assert out == {}
    # Con el lunes libre, pero una receta solo de cena y el hueco de comida: tampoco.
    assert generar.coloca_nevera(hs, [0], [item], [_alitas()], [], set(), random.Random(0)) == {}
    # Una que sirve para comida: al lunes.
    out = generar.coloca_nevera(hs, [0, 1], [item], [_alitas(71, cats=("comida",))], [], set(), random.Random(0))
    assert list(out) == [0]


def test_cambiar_y_poner_prefieren_la_nevera(fake, m):
    with db.conexion() as c:
        _apunta(c, hasta=MARTES)
        f = db.mete_borrador(c, LUNES, "dinner", "r30")
        assert generar.cambia(m, c, f["id"], random.Random(1), hoy=DOMINGO_ANTES)["receta_id"] in ("r70", "r71")
        # Ya hay plato con alitas: otro Cambiar en otro hueco sortea normal.
        g = db.mete_borrador(c, MARTES, "dinner", "r31")
        assert generar.cambia(m, c, g["id"], random.Random(1), hoy=DOMINGO_ANTES)["receta_id"] not in ("r70", "r71")
        # Poner un hueco después de la fecha límite no fuerza alitas.
        db.borra_borrador(c, dt.date.min)
        jueves = LUNES + dt.timedelta(days=3)
        assert generar.pon(m, c, jueves, "dinner", rng=random.Random(2), hoy=DOMINGO_ANTES)["receta_id"] not in ("r70", "r71")
        assert generar.pon(m, c, LUNES, "dinner", rng=random.Random(2), hoy=DOMINGO_ANTES)["receta_id"] in ("r70", "r71")


def test_sincroniza_saca_lo_usado_y_lo_caducado(fake, m):
    with db.conexion() as c:
        _apunta(c, "alitas", hasta=MARTES)
        _apunta(c, "espinacas", hasta=LUNES)
        _apunta(c, "pimientos", hasta=LUNES + dt.timedelta(days=5))
        fake.mete(LUNES, "dinner", "r70")
        generar.sincroniza(m, c, LUNES)            # el plato es de hoy: aún no sale nada
        assert [n["clave"] for n in db.nevera(c)] == ["espinaca", "alita", "pimiento"]   # por fecha límite
        generar.sincroniza(m, c, MARTES)           # pasó el lunes: alitas usadas, espinacas caducadas
        assert [n["clave"] for n in db.nevera(c)] == ["pimiento"]


def test_sincroniza_no_gasta_con_platos_de_antes_de_apuntarlo(fake, m):
    fake.mete(DOMINGO_ANTES, "dinner", "r70")       # alitas del domingo, apuntadas el lunes
    with db.conexion() as c:
        _apunta(c, hasta=MARTES, hoy=LUNES)
        generar.sincroniza(m, c, MARTES)
        assert [n["clave"] for n in db.nevera(c)] == ["alita"]


def _bocata(updated="v1") -> dict:
    """Lleva pesto, pero no en el nombre."""
    return {**_receta(72, cats=("cena",)), "name": "Bocata capresse", "updatedAt": updated,
            "recipeIngredient": [{"note": "1 cucharada de pesto"}, {"note": "1 tomate"}]}


def test_por_ingredientes_genera_cambia_y_sincroniza(fake, m):
    fake.recetas["r72"] = _bocata()
    with db.conexion() as c:
        _apunta(c, "pesto", hasta=MARTES)
        filas = generar.genera(m, c, LUNES, DOMINGO_ANTES, random.Random(3))
        [b] = [f for f in filas if f["receta_id"] == "r72"]
        assert b["fecha"] <= MARTES.isoformat() and b["tipo"] == "dinner"
        # Cambiar otra cena no fuerza otro pesto: ya hay plato.
        otra = next(f for f in filas if f["tipo"] == "dinner" and f["receta_id"] != "r72")
        assert generar.cambia(m, c, otra["id"], random.Random(1), hoy=DOMINGO_ANTES)["receta_id"] != "r72"
        # Aprobado y pasado el día, el pesto sale de la nevera.
        generar.aprueba(m, c, DOMINGO_ANTES)
        generar.sincroniza(m, c, dt.date.fromisoformat(b["fecha"]) + dt.timedelta(days=1))
        assert db.nevera(c) == []


def test_ingredientes_en_cache_hasta_que_cambia_la_receta(fake, m):
    fake.recetas["r72"] = _bocata()
    with db.conexion() as c:
        assert generar.claves_ingredientes(m, c, [fake.recetas["r72"]])["r72"] == {"pesto", "tomate"}
        generar.claves_ingredientes(m, c, [fake.recetas["r72"]])
        assert fake.pedidas == ["receta-72"]                       # la segunda, de la caché
        fake.recetas["r72"] = {**_bocata("v2"), "recipeIngredient": [{"note": "Albahaca"}]}
        assert generar.claves_ingredientes(m, c, [fake.recetas["r72"]])["r72"] == {"albahaca"}
        assert fake.pedidas == ["receta-72", "receta-72"]
        # Una receta que ya no está en Mealie no rompe nada.
        assert generar.claves_ingredientes(m, c, [{"id": "x", "slug": "no-existe"}]) == {}


def test_separa_nevera_solo_a_tiempo():
    receta = {"name": "Alitas", "recipeIngredient": [{"note": "8 alitas de pollo"}, {"note": "1 limón"}]}
    nevera = [{"clave": "alita", "nombre": "Alitas", "hasta": LUNES, "desde": LUNES}]
    quedan, quitado = ingredientes.separa_nevera(
        [((LUNES.isoformat(), "dinner", "a"), receta), ((MARTES.isoformat(), "dinner", "a"), receta)], nevera)
    assert [i["note"] for i in quedan[0][1]["recipeIngredient"]] == ["1 limón"]
    assert len(quedan[1][1]["recipeIngredient"]) == 2          # el martes ya no hay
    assert quitado == [{"name": "Alitas", "recipeIngredient": [{"note": "8 alitas de pollo"}]}]


# --- Endpoints (Mealie y HA del panel) ------------------------------------------------

@pytest.fixture
def cli(monkeypatch):
    f = FakeMealie()
    h = FakeHA()
    monkeypatch.setattr(app_mod, "_cliente", lambda: Mealie("http://mealie", "t", transport=httpx.MockTransport(f)))
    monkeypatch.setattr(app_mod, "_ha", lambda: HA("http://ha", "t", FakeHA.ENTIDAD, transport=httpx.MockTransport(h)))
    monkeypatch.setattr(app_mod, "_hoy", lambda: HOY_PANEL)
    return TestClient(app_mod.app)


def test_nevera_endpoints_y_aviso(cli, monkeypatch):
    assert cli.post("/api/nevera", json={"texto": "pechugas de pollo", "hasta": _d(1)}).json() == \
        {"clave": "pechuga de pollo", "nombre": "Pechugas de pollo", "hasta": _d(1)}
    cli.post("/api/nevera", json={"texto": "2 calabacines", "hasta": _d(3)})
    assert cli.post("/api/nevera", json={"texto": "alitas", "hasta": _d(-1)}).status_code == 422
    assert cli.post("/api/nevera", json={"texto": "  ", "hasta": _d(1)}).status_code == 422
    nv = cli.get("/api/plan").json()["nevera"]
    # Las pechugas las lleva el pollo al curry de mañana (en sus ingredientes); los
    # calabacines, ningún plato.
    curry = [{"fecha": _d(1), "tipo": "dinner", "titulo": "Pollo al curry", "borrador": False}]
    assert [(n["nombre"], n["platos"]) for n in nv] == [("Pechugas de pollo", curry), ("2 calabacines", [])]
    assert cli.post("/api/nevera/quitar", json={"clave": "calabacin"}).json() == {"quitado": True}
    j = cli.get("/api/plan").json()
    assert next(e for e in j["semana"] if e["id"] == 4)["nevera"] == ["Pechugas de pollo"]
    # Por ingredientes: las lentejas de hoy llevan cebolla, aunque no lo diga el nombre.
    cli.post("/api/nevera", json={"texto": "cebolla", "hasta": _d(0)})
    cebolla = next(n for n in cli.get("/api/plan").json()["nevera"] if n["clave"] == "cebolla")
    assert [p["titulo"] for p in cebolla["platos"]] == ["Lentejas", "Tortilla"]
    # Caducado: desaparece solo.
    monkeypatch.setattr(app_mod, "_hoy", lambda: HOY_PANEL + dt.timedelta(days=3))
    assert cli.get("/api/plan").json()["nevera"] == []


def test_compra_no_pide_lo_de_la_nevera(cli):
    cli.post("/api/nevera", json={"texto": "pechugas de pollo", "hasta": _d(1)})
    p = cli.get("/api/compra/plan").json()
    [i] = [i for i in p["items"] if i["nombre"] == "pechugas de pollo"]
    assert i["nevera"] and not i["marcado"] and i["recetas"] == ["Pollo al curry"]
    # Si caduca antes del plato, se compra.
    cli.post("/api/nevera", json={"texto": "pechugas de pollo", "hasta": _d(0)})
    [i] = [i for i in cli.get("/api/compra/plan").json()["items"] if i["nombre"] == "pechugas de pollo"]
    assert not i["nevera"] and i["marcado"]
