"""Backward-compatible import for material_binding."""

import sys

from api.services.tender_shared import material_binding as _impl

sys.modules[__name__] = _impl
