"""Backward-compatible import for word_materials."""

import sys

from api.services.tender_shared import word_materials as _impl

sys.modules[__name__] = _impl
