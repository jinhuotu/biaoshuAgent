"""Backward-compatible import for form_pagination."""

import sys

from api.services.tender_shared import form_pagination as _impl

sys.modules[__name__] = _impl
