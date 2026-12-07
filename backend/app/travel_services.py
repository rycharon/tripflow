"""Compatibility import for the reorganized backend package."""

import sys
from importlib import import_module

sys.modules[__name__] = import_module("backend.app.api.routes.travel_services")
