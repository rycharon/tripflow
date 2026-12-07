"""FastAPI application assembly and compatibility exports."""

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from backend.app.api.errors import install_error_handlers
from backend.app.api.routes import agui, map_proxy, pages, travel_services, trips, weather
from backend.app.core.config import Settings
from backend.app.core.errors import ApiError, conflict
from backend.app.core.lifespan import application_lifespan
from backend.app.integrations.maps import maps_for
from backend.app.services.sessions import Sessions


def create_app(settings=None, *, open_tools=None, initial_model=None, replan_model=None):
    lifespan = application_lifespan(settings, open_tools=open_tools,
                                    initial_model=initial_model, replan_model=replan_model)
    app = FastAPI(title="TripFlow", lifespan=lifespan)
    for router in (trips.router, travel_services.router, weather.router,
                   map_proxy.router, agui.router, pages.router):
        app.include_router(router)
    app.mount("/assets", StaticFiles(directory=pages.FRONTEND_BUILD / "assets", check_dir=False), name="assets")
    install_error_handlers(app)
    return app


app = create_app()
