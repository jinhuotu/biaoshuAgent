"""Backward-compatible import for form_reconcile."""

import sys

from api.services.tender_shared import form_reconcile as _impl

sys.modules[__name__] = _impl
