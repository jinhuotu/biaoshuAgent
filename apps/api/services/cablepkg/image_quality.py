"""Backward-compatible import for image_quality."""

import sys

from api.services.tender_shared import image_quality as _impl

sys.modules[__name__] = _impl
