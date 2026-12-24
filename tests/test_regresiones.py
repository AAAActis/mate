"""Fallas encontradas en la revisión del 24/12/2026. Cada test falla con el código anterior."""
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest_asyncio
from httpx import ASGITransport, AsyncClient

CORDOBA = ZoneInfo("America/Argentina/Cordoba")


def dia(n=0):
    return (datetime.now(CORDOBA) + timedelta(days=n)).strftime("%Y-%m-%d")


def en_utc(minutos, base=None):
    return ((base or datetime.now(timezone.utc)) + timedelta(minutes=minutos)).isoformat(timespec="seconds")


@pytest_asyncio.fixture
async def http(session_a, monkeypatch):
    from mate_api import main, security
    monkeypatch.setenv("RATE_LIMIT_REQUESTS", "1000")
    await security.reset_stores()
    async with AsyncClient(
        transport=ASGITransport(app=main.app, raise_app_exceptions=False),
        base_url="http://test",
        cookies={"mate_sid": session_a},
    ) as c:
        yield c


async def test_la_tarea_aparece_a_la_hora_pedida(session_a):
    from mate_api.main import build_calendar_events
    from mate_api.tools import tool_crear_tarea
    for titulo, hora in (("Dentista", "15:00"), ("Cena", "22:30")):
        await tool_crear_tarea(session_a, {"titulo": titulo, "hora_sugerida": hora, "fecha_sugerida": dia(1)})
    eventos = {e["title"]: (e["date"], e["time"]) for e in await build_calendar_events(session_a)}
    assert eventos == {"Dentista": (dia(1), "15:00"), "Cena": (dia(1), "22:30")}


async def test_la_tarea_de_hoy_sin_hora_aparece(session_a):
    from mate_api.main import build_calendar_events
    from mate_api.tools import tool_crear_tarea
    await tool_crear_tarea(session_a, {"titulo": "Comprar yerba", "fecha_sugerida": dia()})
    assert [e["title"] for e in await build_calendar_events(session_a)] == ["Comprar yerba"]


async def test_migra_una_sola_vez_las_tareas_guardadas_en_utc(session_a):
    from mate_api import database as d
    await d.create_task(session_a, "Cena", "01:30", "2026-12-26")
    async with d.db_transaction() as c:
        await c.execute("PRAGMA user_version = 0")
    for _ in range(2):
        await d.init_db()
    async with d.get_connection() as c:
        fila = await (await c.execute("SELECT due_date, due_time FROM tasks")).fetchone()
    assert tuple(fila) == ("2026-12-25", "22:30")


async def test_visitar_renueva_la_sesion_30_dias(session_a):
    from mate_api import database as d
    await d.update_session_expires_at(session_a)
    faltan = (await d.get_session(session_a)).expires_at_utc - datetime.now(timezone.utc)
    assert faltan > timedelta(days=29)


async def test_avisa_el_evento_proximo_una_sola_vez(session_a):
    from mate_api import database as d
    from mate_api.scheduler import ProactiveScheduler
    await d.create_calendar_block(session_a, "Reunión", en_utc(10), en_utc(70))
    s = ProactiveScheduler()
    s._ask_llm_proactive = AsyncMock(return_value=None)  # sin modelo, igual avisa
    primera = [m for m in await s._evaluate_session(session_a, None) if m.event_type == "evento_proximo"]
    segunda = await s._evaluate_session(session_a, None)
    assert len(primera) == 1 and "Reunión" in primera[0].message
    assert segunda == []


async def test_probar_un_aviso_no_da_500(http, session_a):
    from mate_api import database as d
    await d.create_calendar_block(session_a, "Reunión", en_utc(10), en_utc(70))
    r = await http.post("/api/v1/proactive/trigger", json={"scenario": "proximo_evento"})
    assert r.status_code == 200 and r.json()["triggered"] is True


async def test_la_sesion_devuelve_tono_y_nombre_salteado(http):
    await http.post("/api/v1/profile", json={"skip": True})
    await http.post("/api/v1/tone/mode", json={"tone_mode": "firme"})
    datos = (await http.get("/api/v1/session")).json()
    assert datos["profile_skipped"] is True
    assert datos["tone_mode"] == "firme"


async def test_un_mensaje_suma_uno(http):
    await http.get("/api/v1/session")
    await http.post("/api/v1/chat", json={"message": "buenas"})
    assert (await http.get("/api/v1/session")).json()["session"]["messages_count_today"] == 1


async def test_herramienta_inexistente_no_hace_bucle(session_a):
    from mate_api.agent import MAX_TOOL_CALLS_PER_TURN, LLMResponse, MateAgent, Tone, ToolCall
    agente = MateAgent(session_a, Tone.AMABLE)
    llamadas = 0

    async def chat(*_):
        nonlocal llamadas
        llamadas += 1
        assert llamadas <= MAX_TOOL_CALLS_PER_TURN, "bucle"
        return LLMResponse(tool_calls=[ToolCall(id="x", name="no_existe", arguments={})])

    agente.llm.chat = chat
    await agente._process_with_llm("hola", [])
    assert llamadas == MAX_TOOL_CALLS_PER_TURN


async def test_buscar_hueco_respeta_fecha_y_hora_de_cordoba(session_a):
    from mate_api.tools import tool_buscar_hueco
    r = await tool_buscar_hueco(session_a, {"duracion_minutos": 60, "fecha_iso": dia(1)})
    assert r.data["slots"][0] == (f"{dia(1)}T08:00:00-03:00", f"{dia(1)}T09:00:00-03:00")


async def test_buscar_hueco_no_ofrece_horas_pasadas(session_a):
    from mate_api.tools import tool_buscar_hueco
    r = await tool_buscar_hueco(session_a, {"duracion_minutos": 15})
    assert all(datetime.fromisoformat(i) > datetime.now(timezone.utc) for i, _ in r.data["slots"])


async def test_el_habito_arranca_de_cero_cada_semana(session_a):
    from mate_api import database as d
    h = await d.create_habit(session_a, "Gym", 3)
    async with d.db_transaction() as c:
        await c.execute("UPDATE habits SET done_this_week = 3, last_checkin_date = ?", (dia(-8),))
    assert (await d.list_habits(session_a))[0].done_this_week == 0
    assert await d.complete_habit(session_a, h.id)
    assert (await d.get_habit(session_a, h.id)).done_this_week == 1


async def test_el_historial_mantiene_pregunta_y_respuesta_en_orden(session_a):
    from mate_api import database as d
    for rol, texto in (("user", "p1"), ("assistant", "r1"), ("user", "p2"), ("assistant", "r2")):
        await d.create_message(session_a, rol, texto)
    assert [m["content"] for m in reversed(await d.get_messages(session_a))] == ["p1", "r1", "p2", "r2"]


async def test_el_ics_trae_lo_que_viene(http, session_a):
    from mate_api import database as d
    from mate_api.tools import tool_crear_tarea
    await tool_crear_tarea(session_a, {"titulo": "Dentista", "hora_sugerida": "15:00", "fecha_sugerida": dia(3)})
    token = (await d.get_session(session_a)).ics_token
    ics = (await http.get(f"/api/v1/calendar/{token}.ics")).text
    assert f"DTSTART:{dia(3).replace('-', '')}T180000Z" in ics


async def test_dos_recordatorios_cercanos_no_se_pisan(session_a):
    from mate_api.tools import tool_crear_recordatorio
    for titulo, hora in (("Súper", "10:00"), ("Pan", "10:15")):
        r = await tool_crear_recordatorio(session_a, {"titulo": titulo, "fecha_iso": dia(1), "hora": hora})
        assert r.success, r.error


def test_por_defecto_produccion_queda_cerrada(monkeypatch):
    from mate_api.config import Settings
    monkeypatch.delenv("SESSION_COOKIE_SECURE", raising=False)
    monkeypatch.delenv("DEBUG", raising=False)
    s = Settings(_env_file=None)
    assert s.DEBUG is False and s.SESSION_COOKIE_SECURE is True
